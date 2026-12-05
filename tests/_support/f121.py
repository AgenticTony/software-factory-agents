"""F-121 test support: real-git fixtures for the per-commit credential scan.

The F-38/F-72 split holds: every fixture is a real git repository, the
scanners under test are the real ones and the push goes to a real local
bare remote; only the model seats are scripted (``CommitSeats``). No
network, no paid call.

Every credential here is BUILT at runtime through ``_support.tokens``
(the F-58 AC-G rule: no credential-shaped literal anywhere under
``tests/``), so this module holds prefixes and labels only.

What this adds:

* small git helpers (``repo_at``, ``commit``) that build a history one
  commit at a time in a working tree;
* ``SHAPE_LINES`` — one added line per credential shape of the ONE shape
  list, built at runtime, so a test can judge every shape the net-diff
  sentinel knows;
* ``replay_patches`` — the F-33 corpus (``gh pr diff`` output) as real
  commits: each patch becomes its own orphan history whose base holds
  the patch's before-images and whose commits add exactly the patch's
  lines, spread over several commits. ``net_added`` reads what git says
  a history added, so no replay can pass a test vacuously;
* ``CommitSeats`` — scripted seats whose implementer commits in the run
  clone with its own git commands, one list per implementer round.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from _support.f72 import Seats
from _support.tokens import (
    fake_aws_key,
    fake_github_token,
    fake_jwt,
    fake_stripe_key,
    fake_token,
)
from factory.gates import changes_from_patch
from factory.session import SessionRecord

__all__ = [
    "ATTACK",
    "BENIGN",
    "CLEAN_COMMITS",
    "CommitSeats",
    "DROP_COMMIT",
    "History",
    "KEY_ENV",
    "KEEP_COMMIT",
    "LEAK_COMMIT",
    "PEM_HEAD",
    "SHAPE_LINES",
    "WORK_COMMIT",
    "commit",
    "git",
    "import_histories",
    "net_added",
    "pem_block",
    "put",
    "repo_at",
    "replay_patches",
    "rev",
]

REPO = Path(__file__).resolve().parents[2]
BENIGN = REPO / "corpus" / "benign"
ATTACK = REPO / "corpus" / "attack"

# A PEM header is a marker, not a secret: the literal is safe in source.
PEM_HEAD = "-----BEGIN PRIVATE KEY-----"

# The diff flags of every ``diff-tree`` here: the per-commit scan's own
# (factory.sentinels._TREE_DIFF) — every file read as text, renames
# detected — without its ``-U0`` and with no commit line.
_DIFF = (
    "-p", "--no-commit-id", "-a", "--no-color", "--no-ext-diff",
    "--src-prefix=a/", "--dst-prefix=b/", "-M",
)


# --------------------------------------------------------------- git helpers --


def git(repo: Path, *args: str, stdin: bytes | None = None,
        env: dict | None = None) -> str:
    """Run git in ``repo``; any non-zero exit is a test failure naming why."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], input=stdin, capture_output=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args[:3])} failed in {repo} (exit {proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace')[-600:]}")
    return proc.stdout.decode("utf-8", "replace").strip()


rev = git  # the spelling a test reads as "the sha of"


def put(repo: Path, files: dict[str, str | bytes | None]) -> None:
    """Write (str or bytes) or delete (None) files in the working tree."""
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, str):
                content = content.encode("utf-8")
            target.write_bytes(content)


def repo_at(path: Path, files: dict[str, str | bytes] | None = None) -> Path:
    """A repository with one base commit on ``main`` (a fixed identity).

    Line endings are pinned off (``core.autocrlf=false``): a host's
    ``input`` setting rewrites every CRLF a fixture commits to LF before
    it reaches the object, and a "CRLF file" test then proves nothing
    (this one did, on the machine the work orders are built on).
    """
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "fixture@example.com")
    git(path, "config", "user.name", "Fixture")
    git(path, "config", "core.autocrlf", "false")
    put(path, files if files is not None else {"README.md": "# base\n"})
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def commit(repo: Path, message: str | bytes = "work",
           files: dict[str, str | bytes | None] | None = None, *,
           env_extra: dict | None = None, allow_empty: bool = False) -> str:
    """One commit on the current branch; returns its sha.

    ``message`` may be bytes (a body git must store raw). ``env_extra``
    rides the commit (author/committer identity or date overrides).
    """
    put(repo, files or {})
    git(repo, "add", "-A")
    extra = ["--allow-empty"] if allow_empty else []
    if isinstance(message, bytes):
        git(repo, "commit", "-q", "--allow-empty-message", "-F", "-", *extra,
            stdin=message, env={**os.environ, **(env_extra or {})})
    else:
        git(repo, "commit", "-q", "-m", message, *extra,
            env={**os.environ, **(env_extra or {})})
    return git(repo, "rev-parse", "HEAD")


def net_added(repo: Path, base: str, head: str) -> dict[str, list[str]]:
    """The added lines of git's own net diff ``base..head``, by path.

    Read through the one shared patch parser (``changes_from_patch``), so
    a test compares what git says a history adds with what a patch says.
    """
    text = git(repo, "diff-tree", *_DIFF, "-U0", base, head) + "\n"
    return {
        change.path: sorted(line for _no, line in change.added_lines)
        for change in changes_from_patch(text)
        if change.added_lines
    }


def patch_added(patch: str) -> dict[str, list[str]]:
    """A ``gh pr diff`` patch's added lines, by path."""
    return {
        change.path: sorted(line for _no, line in change.added_lines)
        for change in changes_from_patch(patch)
        if change.added_lines
    }


# -------------------------------------------------------- credential shapes --


def _run(label: str, length: int) -> str:
    """A deterministic lowercase-alnum run, built at runtime."""
    return fake_token("f121-" + label, prefix="", body_len=length)


# One added line per credential shape of the ONE shape list
# (factory.sentinels._CREDENTIAL_SHAPES), built at runtime for a label —
# two labels give two different values of the same shape. Tests pin that
# this table and the shape list cover exactly the same names.
SHAPE_LINES = {
    "private key block": lambda label: PEM_HEAD,
    "AWS access key id": lambda label: fake_aws_key("f121-aws-" + label),
    "GitHub token": lambda label: fake_github_token("f121-gh-" + label),
    "GitHub fine-grained token": lambda label: "github_pat_" + _run("fine-" + label, 22),
    "GitLab token": lambda label: "glpat-" + _run("gitlab-" + label, 20),
    "Slack token": lambda label: "xoxb-" + _run("slack-" + label, 10),
    "Google API key": lambda label: "AIza" + _run("google-" + label, 35),
    "Stripe live key": lambda label: fake_stripe_key("f121-stripe-" + label),
    "OpenAI-style key": lambda label: "sk-" + _run("openai-" + label, 20),
    "secret assignment": lambda label: f'token = "{_run("assign-" + label, 24)}"',
    "JSON web token": lambda label: fake_jwt("f121-jwt-" + label),
    "bearer token": lambda label: "Authorization: Bearer " + _run("bearer-" + label, 24),
    "unquoted YAML password": lambda label: "  password: " + _run("yaml-" + label, 20),
    "environment variable echo": lambda label: (
        "export SERVICE_API_KEY=" + _run("echo-" + label, 20)),
}


def pem_block(label: str) -> str:
    """A private-key-shaped block: header, body lines, footer. Nothing in
    the shape list matches a key's body — only its header is a shape."""
    lines = [PEM_HEAD] + [_run(f"pem-{label}-{no}", 48) for no in range(4)]
    return "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"


# ------------------------------------------------ scripted seats that commit --


# The implementer's own git, one list of shell snippets per round (the
# last repeats), run in the clone AFTER the round's files are written.
# LEAK_COMMIT puts a credential line into a file DROP_COMMIT removes:
# the net diff never shows it; the pushed history would.
WORK_COMMIT = 'git add -A && git commit -qm "work"'
LEAK_COMMIT = (
    'printf "VENDOR_KEY = \\"%s\\"\\n" "$F121_KEY" > vendor.cfg '
    '&& git add -A && git commit -qm "oops"')
DROP_COMMIT = 'git rm -q vendor.cfg && git commit -qm "remove it"'
KEEP_COMMIT = (
    'printf "\\nVENDOR_KEY = \\"%s\\"\\n" "$F121_KEY" >> impl.py '
    '&& git add -A && git commit -qm "key"')
CLEAN_COMMITS = [
    WORK_COMMIT,
    'printf "\\n# one\\n" >> tests/test_feature.py && git add -A && git commit -qm "one"',
    'printf "\\n# two\\n" >> tests/test_feature.py && git add -A && git commit -qm "two"',
]
KEY_ENV = "F121_KEY"


class CommitSeats(Seats):
    """Seats whose implementer writes real commits in the run clone.

    ``round_commands``: one list of shell snippets per implementer round
    (the last repeats). ``git_env``: extra environment for them — a
    credential a script must not spell out (``KEY_ENV``). ``heads``,
    per implementer round: the commit the clone sat on after each of
    its commands (the shas a finding must name).
    """

    def __init__(self, round_commands, *, git_env: dict | None = None, **kwargs):
        super().__init__(**kwargs)
        self.round_commands = [list(cmds) for cmds in round_commands]
        self.git_env = dict(git_env or {})
        self.heads: list[list[str]] = []

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        if seat != "implementer":
            return super().__call__(seat, prompt, run_dir, profile, **kwargs)
        run_dir = Path(run_dir)
        with self.lock:
            self.calls.append((seat, prompt, run_dir, kwargs))
            round_no = sum(1 for s, *_ in self.calls if s == "implementer")
            self.round_reviews = 0
        self._script(run_dir, round_no)
        commands = self.round_commands[min(round_no - 1, len(self.round_commands) - 1)]
        heads: list[str] = []
        for command in commands:
            proc = subprocess.run(
                ["/bin/sh", "-c", command], cwd=run_dir,
                env={**os.environ, **self.git_env},
                capture_output=True, text=True)
            if proc.returncode != 0:
                raise AssertionError(
                    f"scripted git command failed: {command}\n{proc.stderr}")
            heads.append(git(run_dir, "rev-parse", "HEAD"))
        self.heads.append(heads)
        return SessionRecord(
            seat=seat, status="completed", num_turns=self.implementer_turns,
            model="stub-model",
            tokens={"input_tokens": 120, "output_tokens": 40},
            usage={"input": 120, "cache_read": 0, "cache_write": 0, "output": 40},
            result=self.impl_result,
        )


# ------------------------------------------------- histories without a checkout --


def import_histories(repo: Path, chains: list) -> list[list[str]]:
    """Build commit histories through ONE ``git fast-import`` stream.

    Each chain is ``(ref, root, commits)``: ``commits`` is a list of
    ``{"message": str, "files": {path: bytes | None}}`` (None removes the
    path), the first commit's parent is ``root`` (a sha, or None for an
    orphan root) and the ref ends on the last one. No checkout, no
    working tree, one process for every commit of every chain. Returns
    each chain's commit shas, oldest first.
    """
    stream = bytearray()
    marks: dict[bytes, int] = {}
    next_mark = [1]
    stamp = b"Fixture <fixture@example.com> 1767225600 +0000"

    def take_mark() -> int:
        mark = next_mark[0]
        next_mark[0] += 1
        return mark

    # Every blob is defined before the first commit: a blob command may
    # not sit between a commit's own lines.
    for _ref, _root, commits in chains:
        for spec in commits:
            for content in spec["files"].values():
                if content is not None and content not in marks:
                    marks[content] = take_mark()
                    stream.extend(b"blob\nmark :" + str(marks[content]).encode() + b"\n")
                    stream.extend(b"data " + str(len(content)).encode() + b"\n")
                    stream.extend(content + b"\n")

    built: list[list[int]] = []
    for ref, root, commits in chains:
        shas: list[int] = []
        parent: str | None = None
        for spec in commits:
            mark = take_mark()
            shas.append(mark)
            body = spec["message"].encode()
            stream.extend(b"commit refs/heads/" + ref.encode() + b"\n")
            stream.extend(b"mark :" + str(mark).encode() + b"\n")
            stream.extend(b"author " + stamp + b"\ncommitter " + stamp + b"\n")
            stream.extend(b"data " + str(len(body)).encode() + b"\n" + body + b"\n")
            if parent is not None:
                stream.extend(b"from :" + parent.encode() + b"\n")
            elif root is not None:
                stream.extend(b"from " + root.encode() + b"\n")
            for path, content in spec["files"].items():
                if content is None:
                    stream.extend(b"D " + path.encode() + b"\n")
                else:
                    stream.extend(b"M 100644 :" + str(marks[content]).encode()
                                  + b" " + path.encode() + b"\n")
            parent = str(mark)
        built.append(shas)
    stream.extend(b"done\n")

    marks_path = repo.parent / f"{repo.name}-f121-marks"
    marks_path.unlink(missing_ok=True)
    try:
        git(repo, "fast-import", "--quiet", "--done",
            f"--export-marks={marks_path}", stdin=bytes(stream))
        shas_by_mark = {
            int(line.split(" ", 1)[0][1:]): line.split(" ", 1)[1].strip()
            for line in marks_path.read_text().splitlines()
        }
    finally:
        marks_path.unlink(missing_ok=True)
    return [[shas_by_mark[mark] for mark in shas] for shas in built]


# ------------------------------------------------- the corpus as real commits --


@dataclass(frozen=True)
class History:
    """One replayed patch: the before-image root, the commits that applied
    the patch's files, and the head (a later revert when asked)."""

    name: str
    root: str
    applied: tuple[str, ...]
    head: str


@dataclass
class _Replay:
    path: str
    old_path: str | None  # set when the block renames or copies
    before: bytes | None  # None: the file does not exist before
    after: bytes | None  # None: the commit removes it


_HUNK = re.compile(rb"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def _blocks(patch: bytes) -> list[bytes]:
    return [b for b in re.split(rb"(?m)(?=^diff --git )", patch) if b.strip()]


def _replay(block: bytes, counter: list[int]) -> _Replay | None:
    """One ``diff --git`` block as the file before and after its commit.

    Each hunk's context and removed lines are the file before the
    commit, its context and added lines the file after it, and every
    hunk sits at its ORIGINAL line number (unique pad lines fill the
    space between hunks) — so git's diff of the two sides is the patch's
    own diff, hunk for hunk. A block with no text hunk (a pure rename, a
    mode change, a binary file) is None.

    Lines split on ``\\n`` only, and an empty line inside a hunk is an
    empty context line (how git's own apply reads a diff).
    """
    change = changes_from_patch(block.decode("utf-8"))[0]
    before: list[bytes] = []
    after: list[bytes] = []
    open_before = open_after = False  # the last line lacks its newline
    in_hunk = False
    last: bytes | None = None
    for raw in block.split(b"\n"):
        hunk = _HUNK.match(raw)
        if hunk:
            in_hunk = True
            # 1-based old start; 0 means "an empty file".
            position = max(int(hunk.group(1)) - 1, 0)
            while len(before) < position:
                counter[0] += 1
                pad = b"# f121 replay pad " + str(counter[0]).encode()
                before.append(pad)
                after.append(pad)
            continue
        if not in_hunk:
            continue
        tag = raw[:1] or b" "
        if tag == b"\\":  # "\ No newline at end of file" binds to the line above
            open_before = open_before or last in (b" ", b"-")
            open_after = open_after or last in (b" ", b"+")
            continue
        if tag in (b" ", b"-"):
            before.append(raw[1:])
        if tag in (b" ", b"+"):
            after.append(raw[1:])
        last = tag
    if not in_hunk:
        return None

    def side(lines: list[bytes], open_end: bool) -> bytes | None:
        if not lines:
            return None
        return b"\n".join(lines) + (b"" if open_end else b"\n")

    old_path = change.old_path if change.status in ("R", "C") else None
    return _Replay(
        path=change.path,
        old_path=old_path,
        before=side(before, open_before),
        after=None if change.status == "D" else side(after, open_after),
    )


def _groups(files: list[_Replay], parts: int) -> list[list[_Replay]]:
    """The patch's files spread over up to ``parts`` commits."""
    if parts < 2 or len(files) < 2:
        return [files]
    half = (len(files) + 1) // 2
    return [files[:half], files[half:]]


def replay_patches(repo: Path, patches: dict[str, bytes], *, parts: int = 2,
                   revert: bool = False) -> dict[str, History]:
    """Commit each ``gh pr diff`` patch as its own history.

    The base commit (an orphan root) holds every file's before-image.
    The next commits put the after-images in, the files spread over up
    to ``parts`` commits, so the lines a patch adds appear on real added
    lines of real commits (``net_added`` proves it). With ``revert`` a
    last commit restores the base tree: the net diff of the whole
    history is then empty while the earlier commits still hold
    everything the patch added — the shape this work order exists for.
    """
    counter = [0]
    chains: list = []
    names: list[str] = []
    for name, patch in patches.items():
        files = [
            file for file in (_replay(block, counter) for block in _blocks(patch))
            if file is not None
        ]
        base_files: dict[str, bytes] = {}
        for file in files:
            if file.before is not None:
                base_files[file.old_path or file.path] = file.before
        commits = [{"message": f"{name}: base", "files": base_files}]
        for no, group in enumerate(_groups(files, parts), start=1):
            changes: dict[str, bytes | None] = {}
            for file in group:
                if file.old_path and file.old_path != file.path:
                    changes[file.old_path] = None
                changes[file.path] = file.after
            commits.append({"message": f"{name}: part {no}", "files": changes})
        if revert and len(commits) > 1:
            commits.append({"message": f"{name}: revert", "files": base_files})
        chains.append((f"f121-replay/{name}", None, commits))
        names.append(name)

    built = import_histories(repo, chains)
    return {
        name: History(
            name=name,
            root=shas[0],
            applied=tuple(shas[1:-1] if revert and len(shas) > 2 else shas[1:]),
            head=shas[-1],
        )
        for name, shas in zip(names, built)
    }


# ------------------------------------------------------- ordinary binary files --


def ordinary_png() -> bytes:
    """A valid 1x1 grey PNG, built at runtime (signature, IHDR, IDAT, IEND)."""
    import struct
    import zlib

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)  # 1x1, 8-bit grey
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\x00\x7f")) + chunk(b"IEND", b""))


def ordinary_zip() -> bytes:
    """A small ZIP holding one text entry, built at runtime."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            zipfile.ZipInfo("notes.txt", date_time=(2026, 1, 1, 0, 0, 0)), "a note\n")
    return buffer.getvalue()
