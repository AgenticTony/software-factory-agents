"""F-124 test support: review coverage and finding places.

Composed from the same ``_support`` primitives as F-82/F-94 (F-51 AC-7: no
test module imports another). Real: git fixture repos, the clone manager,
the queue, L0/L1 through the pinned srt sandbox, the real prompts and
parsers, the seeded eval's own ``run_l2_review`` and the owner's accept
round. Scripted: every model seat, the CI/gh seams. No network, no paid
session.

What this adds:

* ``BIG_ROUND`` — an implementer round whose diff is past the review cap:
  four filler modules, then impl.py and the contract test. ``UNSHOWN_BIG``
  and ``SHOWN_BIG`` are LITERAL expectations, worked out by hand from the
  cap (200,000 characters) and the filler's line width — never read back
  from the code under test: the cut falls inside ``big_d.py``, so that
  file and every file after it are not shown in full. ``assert_shape``
  fails loudly if a filler edit ever moves the cut.
* ``verdict`` — a verdict with an optional ``reviewed_files`` list;
* ``ReviewSeats`` — scripted seats whose reviewer answer is a function of
  ``(round_no, shape)``, so a scenario can answer the round's review, the
  final review and each re-run differently (the stub records the prompt
  it was handed);
* ``repo_with`` — a real repo with base and head commits, every change
  class available (add, modify, delete, rename, binary, exotic names),
  its config pinned so macOS and CI spell the diff alike;
* ``files_block`` / ``unshown_block`` — the two prompt sections, parsed;
* ``review_files_of`` — the production review context over a real repo
  (imported lazily: on the pre-F-124 tree the name does not exist, and a
  red-first run must fail in the test's own assertion, not an import).
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path

from _support.f72 import IMPL_GOOD, TEST_SOURCE
from factory.session import SessionRecord

__all__ = [
    "BIG_FILES", "BIG_ROUND", "BIG_SCOPE", "FILLER_LINES", "SHOWN_BIG",
    "UNSHOWN_BIG", "ReviewSeats", "c_quote", "changed_lists", "commit",
    "BIG8_FILES", "chmod_x", "diff_of", "diff_of_size", "files_block",
    "files_repo", "filler", "finding", "list_size_repo", "orphan_commit",
    "repo_with", "review_files_of", "round_files", "tracked_spelling",
    "under_bound_round", "unshown_block", "unshown_section", "verdict",
]

# ------------------------------------------------------------ the big diff --

# Each filler module is the same size (652 lines of 95 characters, the
# diff's "+" included), so the cut's position is arithmetic: three files
# are 185,820 characters and sit whole before the 200,000 cap with about
# 14,000 to spare; the fourth straddles it about 14,000 characters in.
# ``_assert_cut_shape`` pins that premise from the prompt's own text.
FILLER_LINES = 652

BIG_FILES = ("big_a.py", "big_b.py", "big_c.py", "big_d.py")
# git lists paths in byte order: the fillers, then impl.py, the test.
UNSHOWN_BIG = ["big_d.py", "impl.py", "tests/test_feature.py"]
SHOWN_BIG = list(BIG_FILES[:3])
BIG_SCOPE = ["impl.py", "tests/test_feature.py", *BIG_FILES]
# Four more fillers of the same size: with the first four a change of
# 3 x 61,940 to 8 x 61,940 characters, to set a diff on either side of
# a bound far above the cap.
MORE_FILES = ("big_e.py", "big_f.py", "big_g.py", "big_h.py")
BIG8_FILES = (*BIG_FILES, *MORE_FILES)


def filler() -> str:
    """One filler module: ``FILLER_LINES`` constant rows, valid Python,
    plain words no sentinel or credential pattern can read as a finding."""
    return "".join(
        f'ROW_{n:06d} = "padding padding padding padding padding padding '
        f'padding padding padding padding"\n'
        for n in range(FILLER_LINES)
    )


BIG_ROUND = {
    "impl.py": IMPL_GOOD,
    "tests/test_feature.py": TEST_SOURCE,
    **{name: filler() for name in BIG_FILES},
}


def round_files(count: int) -> dict:
    """An implementer round's files with ``count`` filler modules (the
    contract test and the green impl.py included)."""
    return {"impl.py": IMPL_GOOD, "tests/test_feature.py": TEST_SOURCE,
            **{name: filler() for name in BIG8_FILES[:count]}}


def under_bound_round(tmp: Path, name: str, target: int
                     ) -> tuple[dict, Path, str, str]:
    """An implementer round whose full diff is exactly ``target``
    characters: the six fillers, and a seventh of whole filler lines
    with one padded line to land on the size. The size is measured in
    repos of this function's own, over the files a round writes (the
    same impl.py base the round fixture has). Returns the round's files
    and the last such repo with its base and head, so a test can grow
    the change by one more commit and know the full diff's size to the
    character."""
    built: list[tuple[Path, str, str]] = []

    def build(files_dict: dict) -> int:
        """One more repo holding ``files_dict``; its diff's size."""
        repo, base, head = repo_with(
            tmp / f"{name}-twin-{len(built)}", "twin",
            base_files={"impl.py": "def answer():\n    return 0\n"},
            head_files=files_dict)
        built.append((repo, base, head))
        return len(diff_of(repo, base, head))

    def files(lines: int, pad: int) -> dict:
        partial = ("".join(filler().splitlines(True)[:lines])
                   + f'PAD = "{"p" * pad}"\n')
        return {**round_files(6), "big_g.py": partial}

    bare = build(files(0, 0))
    per_line = build(files(2, 0)) - build(files(1, 0))
    assert build(files(0, 1)) - bare == 1, "a pad character is one diff character"
    need = target - bare
    assert need > 0, (target, need)
    # whole lines up to the estimate, one back if the hunk header's
    # digits carried it over; the pad line then lands the exact size
    lines = need // per_line
    rest = target - build(files(lines, 0))
    if rest < 0:
        lines -= 1
        rest = target - build(files(lines, 0))
    assert 0 <= rest < 2 * per_line, rest
    files_dict = files(lines, rest)
    got = build(files_dict)
    assert got == target, (got, target)
    repo, base, head = built[-1]
    return files_dict, repo, base, head


def diff_of_size(tmp: Path, name: str, size: int) -> tuple[Path, str, str]:
    """A repo whose ``base...head`` diff is exactly ``size`` characters:
    one added file holding a single padded line (no sandbox reads it)."""
    def build(pad: int):
        return repo_with(
            tmp, f"{name}-{pad}", base_files={"impl.py": "x = 1\n"},
            head_files={"bulk.py": 'pad = "' + "p" * pad + '"\n'})

    repo, base, head = build(0)
    bare = len(diff_of(repo, base, head))
    assert size > bare, (size, bare)
    repo, base, head = build(size - bare)
    got = len(diff_of(repo, base, head))
    assert got == size, (got, size)
    return repo, base, head


def files_repo(tmp: Path, name: str, count: int) -> tuple[Path, str, str]:
    """A repo whose change adds exactly ``count`` one-line files."""
    return repo_with(
        tmp, name, base_files={"impl.py": "x = 1\n"},
        head_files={f"f{i:04d}.py": "v = 1\n" for i in range(count)})


def list_size_repo(tmp: Path, name: str, target: int,
                  count: int = 200) -> tuple[Path, str, str]:
    """A repo whose changed-file list section renders at exactly
    ``target`` characters: ``count`` one-line files under one long
    directory name (the count stays below its own bound; the list's
    size is what grows). Each character of that name is in every path,
    and what the division leaves over goes into the first file's own
    directory, so the section is exact to the character."""
    from factory.gates import FileChange
    from factory.l2 import ReviewFiles
    from factory.pipeline.diffwindow import _changed_files_section

    def paths_of(pad: int, extra: int) -> list[str]:
        return [f"src/{'d' * pad}/" + ("e" * extra + "/" if i == 0 else "")
                + f"{i:04d}.py" for i in range(count)]

    def section(pad: int, extra: int) -> int:
        changes = [FileChange(path=p, status="A", added_lines=[(1, "v = 1")],
                              removed_lines=[]) for p in paths_of(pad, extra)]
        files = ReviewFiles.of(changes, [c.path for c in changes])
        return len("\n".join(_changed_files_section(files)))

    bare = section(0, 0)
    assert target > bare, (target, bare)
    pad, extra = divmod(target - bare, count)
    assert section(pad, extra) == target, (section(pad, extra), target)
    return repo_with(tmp, name, base_files={"impl.py": "x = 1\n"},
                    head_files={p: "v = 1\n" for p in paths_of(pad, extra)})


def verdict(declared: str = "pass", findings=(), reviewed=None) -> str:
    """A verdict JSON; ``reviewed`` (a list of paths) rides as
    ``reviewed_files`` only when given — ``None`` means the key is absent."""
    payload = {"verdict": declared, "findings": list(findings)}
    if reviewed is not None:
        payload["reviewed_files"] = list(reviewed)
    return json.dumps(payload)


def finding(text: str, *, file=None, line=None, severity: str = "major",
            **extra) -> dict:
    """One scripted finding; ``file``/``line`` ride only when not None, so
    a number, a list or an object can be passed as ``file`` too."""
    item = {"id": "R-1", "axis": "spec", "severity": severity, "text": text}
    if file is not None:
        item["file"] = file
    if line is not None:
        item["line"] = line
    item.update(extra)
    return item


# ------------------------------------------------------------------- seats --

NO_VOTE = "I read the finding; it holds."   # not vote JSON: nothing drops


class ReviewSeats:
    """Scripted seats over the real pipeline, one reviewer wide.

    ``impls``: one ``{path: content | None}`` per implementer round (the
    last repeats; ``None`` deletes). Every round also writes the green
    impl.py and the contract test unless the script names them.

    ``answer(round_no, shape)`` returns the reviewer's verdict text.
    ``shape`` tells the fan-outs apart by what the seat was handed: the
    FIRST reviewer call of a round is ``"round"``; a call repeating the
    round's previous reviewer prompt verbatim is ``"rerun"`` (the one
    re-run of an invalid seat); any other is ``"final"`` (the F-41 final
    full review). The verifier's answer is ``verifier`` (default: not a
    vote, so nothing is dropped).
    """

    def __init__(self, impls, answer, verifier: str = NO_VOTE,
                 resumable: bool = False, repair=None):
        self.impls = list(impls)
        self.answer = answer
        self.verifier = verifier
        # ``resumable``: every reviewer session reports a session id, so
        # the parent may offer it an F-85 repair turn; ``repair(round_no,
        # call_no)`` answers that turn (a runner call carrying
        # ``resume``), recorded in ``repair_calls`` and never counted as
        # a reviewer prompt.
        self.resumable = resumable
        self.repair = repair
        self.repair_calls: list[dict] = []
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str, dict]] = []
        self.round_prompts: dict[int, list[str]] = {}

    def prompts(self, seat: str) -> list[str]:
        return [prompt for s, prompt, _ in self.calls if s == seat]

    def count(self, seat: str) -> int:
        return sum(1 for s, _, _ in self.calls if s == seat)

    @staticmethod
    def _script(run_dir: Path, round_no: int, impls: list) -> None:
        script = impls[min(round_no - 1, len(impls) - 1)] if impls else {}
        wrote = set()
        for rel, content in script.items():
            target = run_dir / rel
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            wrote.add(rel)
        for rel, content in (("impl.py", IMPL_GOOD),
                             ("tests/test_feature.py", TEST_SOURCE)):
            if rel in wrote:
                continue
            target = run_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

    def _shape(self, round_no: int, prompt: str) -> str:
        seen = self.round_prompts.setdefault(round_no, [])
        seen.append(prompt)
        if len(seen) == 1:
            return "round"
        return "rerun" if prompt == seen[0] else "final"

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        run_dir = Path(run_dir)
        resuming = seat == "reviewer" and kwargs.get("resume") is not None
        with self.lock:
            if resuming:
                # A repair turn belongs to the round its seat ran in:
                # no implementer call is in flight.
                round_no = sum(1 for s, _, _ in self.calls if s == "implementer")
                self.repair_calls.append(dict(kwargs))
                result = self.repair(round_no, len(self.repair_calls))
                session_id = "sid-repair"
            else:
                self.calls.append((seat, prompt, kwargs))
                round_no = sum(1 for s, _, _ in self.calls if s == "implementer")
                shape = (self._shape(round_no, prompt)
                         if seat == "reviewer" else None)
                session_id = (f"sid-{len(self.calls)}"
                              if self.resumable and seat == "reviewer" else None)
                result = None
        if result is None:
            if seat == "implementer":
                self._script(run_dir, round_no, self.impls)
                result = "Implemented."
            elif seat == "reviewer":
                result = self.answer(round_no, shape)
            elif seat == "verifier":
                result = self.verifier
            else:
                result = "no ruling from this stub"
        return SessionRecord(
            seat=seat, status="completed", num_turns=1, model="stub-model",
            session_id=session_id,
            tokens={"input_tokens": 60, "output_tokens": 10},
            usage={"input": 60, "cache_read": 0, "cache_write": 0,
                   "output": 10},
            result=result,
        )


# ---------------------------------------------------------------- the diff --

def diff_of(repo: Path, base: str, head: str) -> str:
    """The diff the round's reviewer prompt carries: the orchestrator's
    own command (``hardened_git``), raw."""
    from factory.gates import git

    return git(repo, "diff", "--no-color", "--no-ext-diff",
               f"{base}...{head}")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True
    ).stdout.decode("utf-8", "replace").strip()


def c_quote(path: str) -> str:
    """A path the way git's diff headers spell an exotic one (C style,
    double-quoted, bytes over 0x7e as octal) — the TEST side's own
    encoding, so a quoted spelling in a test is not produced by the code
    under test."""
    out = []
    for byte in path.encode("utf-8"):
        char = chr(byte)
        if char in '"\\':
            out.append("\\" + char)
        elif byte < 0x20 or byte > 0x7E:
            out.append(f"\\{byte:03o}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def commit(repo: Path, files: dict) -> str:
    """One more commit on the current branch: ``files`` written (bytes or
    text), then committed. Returns its sha."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


def repo_with(tmp: Path, name: str, base_files: dict, head_files: dict = {},
              renames: dict = {}, deletes=(), config: dict = {}
              ) -> tuple[Path, str, str]:
    """A real repo: ``base_files`` committed on main, then a ``feature``
    branch where ``renames`` (old -> new) are moved FIRST, ``head_files``
    are written (a rename's new path may be among them: a content
    change), and ``deletes`` removed — committed as the head when the
    branch holds any change. Returns ``(repo, base_sha, head_sha)``
    (``head_sha`` is the base when nothing changed: add commits with
    :func:`commit`).

    The repo's config is pinned where a global setting would otherwise
    decide how the diff is spelled (``core.quotePath``: exotic paths
    quoted; ``core.autocrlf``: off; ``diff.renames``: on), so macOS and
    the CI host read the same bytes. ``config`` sets more of the repo's
    own git configuration after those (a scenario's ``diff.renames``).
    """
    repo = tmp / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.com")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "core.quotePath", "true")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "diff.renames", "true")
    for key, value in config.items():
        _git(repo, "config", key, value)
    commit(repo, dict(base_files))
    _git(repo, "commit", "--amend", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    for old, new in renames.items():
        _git(repo, "mv", old, new)
    for rel in deletes:
        _git(repo, "rm", "-q", rel)
    changed = bool(renames) or bool(deletes)
    if head_files or changed:
        if head_files:
            commit(repo, dict(head_files))
        else:
            _git(repo, "commit", "-m", "head")
        head = _git(repo, "rev-parse", "HEAD")
    else:
        head = base
    return repo, base, head


def chmod_x(repo: Path, rel: str) -> str:
    """One more commit that only flips a file's mode to executable:
    a section with no hunk at all. Returns the new head sha."""
    _git(repo, "update-index", "--chmod=+x", rel)
    _git(repo, "commit", "-m", "mode")
    return _git(repo, "rev-parse", "HEAD")


def orphan_commit(repo: Path, files: dict) -> str:
    """A commit on a branch with NO ancestor in common with the repo's
    other history (an unrelated root): no merge-base exists between the
    two. Returns its sha; the repo is left on that branch."""
    _git(repo, "checkout", "-q", "--orphan", "orphan")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "orphan")
    return _git(repo, "rev-parse", "HEAD")


def tracked_spelling(repo: Path, ref: str, prefix: str) -> str:
    """The one tracked path under ``ref`` starting with ``prefix``, as git
    spells it (a macOS checkout may hand back another Unicode form than
    the test wrote; git's own bytes are the diff's truth)."""
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "--name-only", "-z", ref],
        check=True, capture_output=True).stdout.decode("utf-8")
    matches = [p for p in out.split("\x00") if p.startswith(prefix)]
    assert len(matches) == 1, matches
    return matches[0]


def review_files_of(repo: Path, base: str, head: str, *, delta_base=None,
                    delta=None):
    """The production review context over a real repo (F-124). Imported
    here, lazily: the name does not exist on the pre-F-124 tree."""
    from factory.pipeline.diffwindow import review_files

    return review_files(repo, base, head, delta_base=delta_base, delta=delta)


# ---------------------------------------------------------- prompt sections --

_FILES_LISTS = re.compile(
    r"^## Changed files[^\n]*\n(.*?)(?=^## |\Z)", re.S | re.M)
_JSON_LIST = re.compile(r"```json\n(.*?)\n```", re.S)
_UNSHOWN = re.compile(
    r"^## Files not shown in full[^\n]*\n(.*?)(?=^## |\Z)", re.S | re.M)


def changed_lists(prompt: str) -> list[list[dict]]:
    """Every file list under the prompt's ``## Changed files`` heading, in
    order (one list; two on a fix round: the delta's, then the full
    diff's). Fails with the reason when the prompt carries none."""
    match = _FILES_LISTS.search(prompt)
    assert match, "no file list in the prompt the reviewer received"
    return [json.loads(block) for block in _JSON_LIST.findall(match.group(1))]


def files_block(prompt: str) -> list[dict]:
    """The complete changed-file list (the last list: a fix round's second
    list is the whole diff's)."""
    return changed_lists(prompt)[-1]


def unshown_section(prompt: str):
    """The text under ``## Files not shown in full``, or None when the
    prompt cuts nothing."""
    match = _UNSHOWN.search(prompt)
    return None if match is None else match.group(1)


def unshown_block(prompt: str) -> "list[str] | None":
    """Every path the ``## Files not shown in full`` section lists, sorted
    (the section names each cut text's files in a list of its own), or
    None when the prompt cuts nothing."""
    section = unshown_section(prompt)
    if section is None:
        return None
    return sorted({path for block in _JSON_LIST.findall(section)
                   for path in json.loads(block)})
