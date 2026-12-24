"""Publishing a validated branch: the push and ``gh pr create`` (F-10 AC-13).

These are the only two places the factory acts on the outside world with
the orchestrator's credentials, so both are fenced in code:

* :func:`push_branch` pushes exactly one ref — the run's own branch,
  pointed at **the validated commit**, by an explicit
  ``<sha>:refs/heads/X`` refspec, to the profile's remote URL (never a
  configured remote name, so no ``remote.*.push``/``mirror`` config
  applies), with no force and no tags. The source is the object name, not
  the branch: the branch lives in the agent-owned work clone and a
  surviving implementer process (F-06 documents setsid escapees) could
  move it after L0/L1/L2 validated the head — pushing the sha publishes
  the validated tree whatever the branch points at now. After the push,
  ``ls-remote`` must read the ref back as exactly that sha, or the
  publish fails before any PR opens. It refuses — **before any git
  process starts** — the default branch, any branch outside the
  ``factory/`` namespace, any branch the run did not create, and anything
  that isn't a plain branch name (refspec syntax, ``+`` force, ``HEAD``).
  The factory's own repo can't have branch protection on a free private
  plan, so this check is the only guard on its ``main``.
* :func:`gh_pr_create` opens the PR. The factory never merges: merging is
  the owner's act (TASK-CONTRACT §3, v0 everything is ``merge: human``).

Every git call uses :data:`factory.runs.GIT_HARDENING` (no hooks, no
fsmonitor): the run's clone was written by an agent.
"""

from __future__ import annotations

import base64
import json
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from factory import gitcmd
from factory.attribution import attribution_match, title_attribution_match
from factory.egress import check_secrets
from factory.gates import GateError
from factory.gitcmd import GIT_HARDENING
from factory.sentinels import credential_commits, is_scrubbable_secret

BRANCH_PREFIX = "factory/"
_BRANCH_RE = re.compile(r"^factory/[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)*$")
_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_GITHUB_REMOTE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
# Fenced code blocks in a PR body (:func:`factory.prbody.fence` output —
# a fence line of N backticks closed by another of exactly N). The
# implementer's notes and the validator report's JSON ride inside them
# and may legitimately QUOTE a trailer — a reviewer finding that quotes
# "Co-Authored-By: Claude …" is evidence, not attribution. An unclosed
# fence never matches, so its content stays scanned (fail closed).
_FENCE_RE = re.compile(r"^(`{3,})[^\n]*\n[\s\S]*?^\1[ \t]*$", re.M)


def check_pr_text(title: str, body: str, *, secrets: Sequence[str] = ()) -> None:
    """Refuse a PR whose title or body carries a literal session secret
    (F-43 AC-2, C-1), or whose FREE TEXT carries an AI attribution (F-42
    AC-2; PR #89 review finding 2).

    The literal check scans title AND body — fences included — for every
    caller-known secret (the orchestrator passes the seat token): it is a
    second, independent fence that assumes the egress seam
    (:func:`factory.egress.scrub_session_text`) may have FAILED, so it
    never depends on the body having been scrubbed. The refusal names
    itself without echoing the token (the message travels into escalation
    notes the owner reads).

    Fenced blocks are skipped by the attribution half only (quoted
    material is evidence, not attribution); the title and every unfenced
    line are the PR's own words and may not carry
    :data:`factory.attribution.ATTRIBUTION_PATTERNS`. A squash commit
    builds its message from this title and the branch's commits — L0
    already gates the commits — so refusing the free text closes the
    inheritance path. The orchestrator calls this BEFORE
    :func:`push_branch`; :func:`gh_pr_create` calls it again as the
    attribution seam's backstop (without secrets — it has none; the
    literal fence is the orchestrator-side call).

    Raises:
        PushRefused: A literal secret appears in the title or body (named,
            not echoed), or the free text matched an attribution pattern.
            Raised before any git or gh process starts.
        TypeError: ``secrets`` is a bare ``str``
            (:func:`factory.egress.check_secrets` — round 2's class fix).
    """
    secrets = check_secrets(secrets)
    for secret in secrets:
        # The ONE rule for what counts as a secret (review round 1,
        # finding 10): shared with scrub_literal via
        # :func:`factory.sentinels.is_scrubbable_secret`, so F-59 cannot
        # change the seam's rule and leave the fence's behind.
        if is_scrubbable_secret(secret) and (secret in title or secret in body):
            raise PushRefused(
                "refusing to open a PR whose title or body carries a "
                "literal session credential (a seat token; not echoed "
                "here) — the egress seam should have scrubbed it; "
                "nothing was pushed"
            )
    match = title_attribution_match(title) or attribution_match(
        _FENCE_RE.sub("", body)
    )
    if match is not None:
        name, line = match
        raise PushRefused(
            f"refusing to open a PR whose title/body carries an AI "
            f"attribution ({name}): {line[:200]!r} — remove it; a human "
            "Co-Authored-By passes, machine attribution does not"
        )


class PushRefused(Exception):
    """The orchestrator refused to push or open a PR for this ref."""


def _b64_core(raw: bytes, alignment: int,
              encoder=base64.b64encode) -> str:
    """The base64 chars that encode ``raw``'s bits and nothing else,
    when ``raw`` starts ``alignment`` bytes (0/1/2) into the stream.

    A secret embedded mid-stream is not the base64 of the secret: the
    chars around its byte range mix in the neighbours' bits. A char is
    pure (depends only on ``raw``) iff its 6-bit window [6j, 6j+6) lies
    inside the secret's bit range [8·alignment, 8·(alignment+len)) —
    so the core starts at char ⌈8·alignment/6⌉ and ends at char
    ⌊8·(alignment+len)/6⌋. The three cores together cover every
    alignment a stream can present; each is long enough to match only
    on the secret (MIN_SECRET_LEN=8 keeps the shortest core ≥ 10
    chars)."""
    encoded = encoder(b"\x00" * alignment + raw).decode("ascii")
    start = -(-8 * alignment // 6)  # ceil
    end = (8 * (alignment + len(raw))) // 6
    return encoded[start:end]


def _secret_forms(secret: str) -> "list[tuple[str, str]]":
    """Every ``(label, needle)`` the push-content fence matches.

    The literal and the simple encodings — hex (both cases),
    URL-percent-encoded, base64 and base64url at all three byte
    alignments. Shape scanning is inherently bypassable (gzip,
    reversal, splitting defeat it); the literal plus the trivially
    computable encodings are the boundary, and the refusal names which
    form it caught so the owner can judge the neighbourhood."""
    raw = secret.encode("utf-8")
    forms = [
        ("literal", secret),
        ("hex", raw.hex()),
        ("hex", raw.hex().upper()),
        ("url-encoded", urllib.parse.quote(secret, safe="")),
    ]
    for encoder, label in (
        (base64.b64encode, "base64"),
        (base64.urlsafe_b64encode, "base64url"),
    ):
        for alignment in range(3):
            core = _b64_core(raw, alignment, encoder)
            if core:
                forms.append((label, core))
    return forms


# F-62 round 1: the push-content scan reads object bytes in chunks of
# this size (streamed, never one whole string), carrying an overlap of
# longest-needle − 1 bytes between chunks so a needle cannot straddle a
# boundary unseen. Public so the boundary-straddling test can aim at it.
PUSH_SCAN_CHUNK = 1 << 20  # 1 MiB


def check_push_content(
    repo: Path,
    base_sha: str,
    head_sha: str,
    *,
    secrets: "Sequence[str]" = (),
) -> None:
    """Refuse a push whose OBJECTS carry a session secret (F-62 AC-2)
    — the fence :func:`check_pr_text` gives the PR TEXT, applied to the
    PR's main content: everything the push transfers.

    The orchestrator calls this directly after ``check_pr_text`` and
    before :func:`push_branch``, with the same ``egress_secrets`` tuple
    (every provider token the run's profile resolves to, F-59). Nothing
    is pushed: the refusal is the same
    :class:`PushRefused` the PR-text fence raises, so the existing
    escalation path (``publish_refused``) handles it unchanged.

    What is scanned — exactly what leaves. ``git push`` transfers every
    object reachable from ``head`` that the remote lacks: intermediate
    commits' trees and blobs (round 1: an add-then-delete pair or an
    orphan branch merged ``-s ours`` publishes objects the NET DIFF of
    base..head never shows) and every parent of a merge. So the scan is
    over the object set — ``git rev-list --objects base..head`` — with
    every object streamed through ONE hardened ``git cat-file
    --batch``: blobs raw, trees raw (an entry NAME carrying the secret
    is caught in the tree's bytes), commits raw (message AND
    author/committer fields). ``cat-file`` serves object bytes; it
    never applies a textconv or diff driver (a repo ``.gitattributes``
    or the owner's global diff config cannot change what the scan
    sees), so diff-side flags are moot by construction.

    Objects are scanned STREAMED, in :data:`PUSH_SCAN_CHUNK` chunks
    with a longest-needle − 1 byte overlap (a needle cannot straddle a
    chunk boundary unseen); nothing is buffered whole — a 50 MB publish
    costs kilobytes, not the diff text times six.

    Secrets shorter than the scrub floor are ignored
    (:func:`factory.sentinels.is_scrubbable_secret` — the same rule the
    PR-text fence and the egress seam apply; ``egress_secrets`` is
    the run's provider tokens (:func:`factory.provider.run_secrets` over
    the run's profile — F-59), and an empty sequence must match
    nothing).

    The refusal names the object kind and its path (or the commit SHA)
    and the encoding — never the secret or the matched bytes: the
    message travels into escalation notes the owner reads. A path that
    ITSELF carries a secret form is needle-redacted before naming.

    Fail closed: a failed rev-list/cat-file, a missing object, a stream
    that ends early, or a scan that exceeds the remote-call timeout is
    a refusal — an unreadable corpus is never an OK one.

    Args:
        repo: The clone holding the validated ``head_sha``.
        base_sha: The merge-base the branch grew from.
        head_sha: The commit L0/L1/L2 validated.
        secrets: The run's egress secrets (see
            :func:`factory.egress.check_secrets` for the shape rules).

    Raises:
        PushRefused: A secret (in a matched form) appears in an object
            being published; or the object corpus could not be read
            (fail closed).
        TypeError: ``secrets`` is a bare ``str`` or holds a non-str
            element (:func:`factory.egress.check_secrets`).
    """
    secrets = check_secrets(secrets)
    needles: list[tuple[str, str, bytes]] = [
        (label, needle, needle.encode("utf-8"))
        for secret in secrets
        if is_scrubbable_secret(secret)
        for label, needle in _secret_forms(secret)
    ]
    if not needles:
        return
    longest = max(len(encoded) for _label, _needle, encoded in needles)

    def redact_needles(text: str) -> str:
        """Blank every needle span — the refusal names the file, and a
        file whose NAME carries the secret must not echo it."""
        for _label, needle, _encoded in needles:
            text = text.replace(needle, "[redacted]")
        return text

    def refuse(where: str, kind: str, label: str) -> "PushRefused":
        return PushRefused(
            f"refusing to push: {redact_needles(where)} "
            f"(a {kind} in the published range "
            f"{base_sha[:12]}..{head_sha[:12]}) carries a literal "
            f"session credential in its {label} form (not echoed here) "
            "— nothing was pushed"
        )

    repo = Path(repo)
    listing = remote_call(
        [
            "git", *GIT_HARDENING, "-C", str(repo),
            "rev-list", "--objects", f"{base_sha}..{head_sha}",
        ],
        what="secret scan object listing of the published range",
    )
    if listing.returncode != 0:
        raise PushRefused(
            "cannot list the published objects for the secret scan "
            f"(git rev-list {base_sha[:12]}..{head_sha[:12]} failed: "
            f"{listing.stderr.strip()[:300]}) — nothing was pushed"
        )
    objects: list[tuple[str, str]] = []
    for line in listing.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        sha, _, path = line.partition(" ")
        objects.append((sha, path.strip()))
    if not objects:
        return

    deadline = time.monotonic() + NET_TIMEOUT_SEC
    batch = subprocess.Popen(
        ["git", *GIT_HARDENING, "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, **GIT_NET_ENV},
    )
    assert batch.stdin is not None and batch.stdout is not None
    try:
        for sha, path in objects:
            where = path or sha[:12]
            try:
                batch.stdin.write((sha + "\n").encode())
                batch.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise PushRefused(
                    "cannot scan the published objects for session "
                    f"secrets (cat-file died: {exc}) — nothing was pushed"
                ) from exc
            header = _batch_read_line(batch.stdout, deadline)
            # A served object answers "<sha> <kind> <size>"; a missing
            # one answers "<sha> missing" (two tokens — caught by the
            # length guard, with the kind check naming it for the
            # reader). Empty/garbage headers fail closed the same way.
            parts = header.split() if header else []
            if len(parts) < 3 or parts[1] == b"missing":
                raise PushRefused(
                    f"cannot scan the published objects: {sha[:12]} "
                    "is missing from the local object store — nothing "
                    "was pushed"
                )
            kind = parts[1].decode(errors="replace")
            try:
                size = int(parts[2])
            except ValueError:
                raise PushRefused(
                    f"cannot scan the published objects: unreadable "
                    f"cat-file header for {sha[:12]} — nothing was pushed"
                ) from None
            # Stream the object bytes: chunked, with an overlap of
            # longest-needle − 1 bytes so no needle straddles unseen.
            carry = b""
            remaining = size
            while remaining > 0:
                want = min(PUSH_SCAN_CHUNK, remaining)
                data = _batch_read_exactly(batch.stdout, want, deadline)
                remaining -= want
                window = carry + data
                for label, _needle, encoded in needles:
                    if encoded in window:
                        raise refuse(where, kind, label)
                carry = window[-(longest - 1):] if longest > 1 else b""
            _batch_read_exactly(batch.stdout, 1, deadline)  # trailing \n
        try:
            batch.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        returncode = batch.wait(
            timeout=max(1.0, deadline - time.monotonic()))
        if returncode != 0:
            raise PushRefused(
                "cannot scan the published objects: git cat-file exited "
                f"{returncode} — nothing was pushed"
            )
    finally:
        if batch.poll() is None:
            batch.kill()
            batch.wait()


def _batch_read_exactly(stream, count: int, deadline: float) -> bytes:
    """Read exactly ``count`` bytes from cat-file's stdout, bounded by
    ``deadline``; EOF or a stall is a PushRefused (fail closed)."""
    buffer = bytearray()
    fd = stream.fileno()
    while len(buffer) < count:
        left = deadline - time.monotonic()
        if left <= 0:
            raise PushRefused(
                "cannot scan the published objects: git cat-file "
                "stalled — nothing was pushed"
            )
        ready, _, _ = select.select([fd], [], [], min(left, 5.0))
        if not ready:
            continue
        chunk = os.read(fd, count - len(buffer))
        if not chunk:
            raise PushRefused(
                "cannot scan the published objects: the stream ended "
                "early — nothing was pushed"
            )
        buffer += chunk
    return bytes(buffer)


def _batch_read_line(stream, deadline: float) -> bytes:
    """One ``\\n``-terminated cat-file header line, bounded by
    ``deadline``; b'' on EOF (the caller fails closed)."""
    line = bytearray()
    while True:
        byte = _batch_read_exactly(stream, 1, deadline)
        if byte == b"\n":
            return bytes(line)
        line += byte
        if len(line) > 4096:  # a header is a sha, a kind, a size
            raise PushRefused(
                "cannot scan the published objects: unreadable cat-file "
                "header — nothing was pushed"
            )


# How many of a range's credential findings the refusal names.
_PUSH_REFUSED_SHOWN = 5


def check_push_commits(
    repo: Path,
    base_sha: str,
    head_sha: str,
    *,
    timeout_sec: float | None = None,
) -> None:
    """Refuse a push whose COMMITS carry a credential (F-121 AC-3).

    :func:`check_push_content` reads every object for the run's OWN
    tokens. This reads every commit for every credential SHAPE — the
    scan L0 runs (:func:`factory.sentinels.credential_commits`), run
    again here so that a push made outside a round is covered too: the
    sweep's CI fix round, the accept release, the escalation publish.
    :func:`push_branch` calls it for every push that names its base.

    The refusal names the commits and the paths, never the values: it
    travels into escalation notes the owner reads.

    Fail closed: a range that cannot be read to its end is a refusal —
    an unreadable range is never a clean one.

    Args:
        repo: The clone holding ``base_sha`` and ``head_sha``.
        base_sha: The commit the published range grows from.
        head_sha: The commit the push publishes.
        timeout_sec: How long the scan may take (default
            :data:`NET_TIMEOUT_SEC`, read at call time).

    Raises:
        PushRefused: A commit in ``base_sha..head_sha`` carries a
            credential-shaped string, or the range could not be read.
    """
    try:
        findings = credential_commits(
            repo, base_sha, head_sha,
            timeout_sec=NET_TIMEOUT_SEC if timeout_sec is None else timeout_sec)
    except GateError as exc:
        raise PushRefused(
            f"cannot scan the commits being published ({exc}) — nothing "
            "was pushed") from exc
    if findings:
        shown = "; ".join(finding.text for finding in findings[:_PUSH_REFUSED_SHOWN])
        more = len(findings) - _PUSH_REFUSED_SHOWN
        raise PushRefused(
            f"refusing to push: {shown}"
            + (f"; and {more} more" if more > 0 else "")
            + " — nothing was pushed"
        )


class PublishError(Exception):
    """git push or gh failed."""


class RemoteCallTimeout(PublishError):
    """A prompt-disabled remote call exceeded its timeout (F-45 AC-3).

    Subclasses :class:`PublishError` so the publish paths, the concurrency
    count and the CLI all keep their existing error currency; the
    orchestrator's fetch sites re-wrap it as ``RunError``.
    """


# F-45 AC-3 (M-7): every remote call — publish-side push, the ls-remote
# readback, ``gh pr create``, and the orchestrator's fetches/ls-remote —
# runs through :func:`remote_call`, prompt-disabled and time-bounded. A
# private HTTPS remote with an expired credential helper would otherwise
# sit git on a username prompt (invisible: /dev/tty) while the run lease
# is held.
GIT_NET_ENV = {"GIT_TERMINAL_PROMPT": "0"}
# gh does NOT honour GIT_TERMINAL_PROMPT. gh's own switch is
# GH_PROMPT_DISABLED (``gh help environment``: "set to any value to
# disable interactive prompting in the terminal"), which kills its
# interactive auth/device-flow prompts; GIT_TERMINAL_PROMPT stays set for
# any git credential helper gh itself shells out to. The wrapper's timeout
# is the provable backstop: whatever gh does, the call cannot outlive it.
GH_NET_ENV = {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
NET_TIMEOUT_SEC = 300


def remote_call(cmd: Sequence[str], *, env_extra: dict | None = None,
                timeout_sec: int | None = None,
                what: str | None = None) -> subprocess.CompletedProcess:
    """Run ONE remote git/gh call, prompt-disabled and time-bounded.

    The single wrapper every remote call goes through (F-45 AC-3, the
    mechanism ``_fetch_sha`` pioneered in round 3 of the F-26 review — one
    mechanism, not one per call site). ``GIT_TERMINAL_PROMPT=0`` by default;
    gh callers pass ``env_extra=GH_NET_ENV``. The default timeout resolves
    from :data:`NET_TIMEOUT_SEC` at CALL time (tests shrink it by patching
    the module attribute).

    Args:
        cmd: The command to run (git/gh and arguments).
        env_extra: Env overrides merged over ``os.environ`` (default
            :data:`GIT_NET_ENV`).
        timeout_sec: Timeout in seconds (default :data:`NET_TIMEOUT_SEC`).
        what: A human label for the timeout message (default: the first
            three argv words).

    Returns:
        The completed process (captured stdout/stderr).

    Raises:
        RemoteCallTimeout: The call exceeded ``timeout_sec`` — a hung
            credential helper, an auth flow or a server that never
            answered, never a prompt waiting for the owner.
    """
    timeout = NET_TIMEOUT_SEC if timeout_sec is None else timeout_sec
    env = {**os.environ, **(GIT_NET_ENV if env_extra is None else env_extra)}
    label = what or " ".join(str(part) for part in list(cmd)[:3])
    try:
        return gitcmd.run_argv(
            [str(part) for part in cmd], capture=True, text=True,
            env=env, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RemoteCallTimeout(
            f"{label} timed out after {timeout}s — prompts were disabled on "
            "the call (GIT_TERMINAL_PROMPT=0 and, for gh, GH_PROMPT_DISABLED=1), "
            "so this is a hung credential helper, an auth flow or a server "
            "that never answered, not a prompt waiting for you"
        ) from exc


@dataclass(frozen=True)
class PullRequest:
    """What the orchestrator asks the PR seam to open.

    ``draft`` (F-72 AC-3): open the PR as a DRAFT — the shape an
    escalation PR takes, visibly not-ready-for-review. ``label``: one
    label the PR carries (the factory's escalation label); ``None`` opens
    without one (the validated path, unchanged).
    """

    remote: str
    base: str
    head: str
    title: str
    body: str
    draft: bool = False
    label: str | None = None


def check_branch(branch: str, *, created: set[str] | frozenset[str], default_branch: str) -> str:
    """Validate a branch the orchestrator is about to publish.

    Returns:
        The full ref name ``refs/heads/<branch>``.

    Raises:
        PushRefused: The branch is the default branch, outside the
            ``factory/`` namespace, not created by this run, or not a plain
            branch name.
    """
    if not isinstance(branch, str) or not branch:
        raise PushRefused(f"refusing to publish an empty branch name: {branch!r}")
    if branch in (default_branch, f"refs/heads/{default_branch}") or branch.endswith(
        f":refs/heads/{default_branch}"
    ):
        raise PushRefused(f"refusing to push the default branch {default_branch!r}")
    if not _BRANCH_RE.match(branch) or ".." in branch or branch.endswith((".lock", ".")):
        raise PushRefused(
            f"refusing to push {branch!r}: the orchestrator only pushes plain branch "
            f"names under {BRANCH_PREFIX!r} (no refspecs, no force, no HEAD)"
        )
    if branch not in created:
        raise PushRefused(f"refusing to push {branch!r}: this run did not create it")
    return f"refs/heads/{branch}"


def push_branch(
    repo: Path,
    remote_url: str,
    branch: str,
    *,
    sha: str,
    created: set[str] | frozenset[str],
    default_branch: str,
    lease_sha: str | None = None,
    base_sha: str | None = None,
) -> None:
    """Push the validated commit, and nothing else, to the remote URL.

    Args:
        repo: The clone holding the validated ``sha``.
        remote_url: The profile's ``repo.remote`` URL (or a path, in tests).
        branch: The branch to publish (``factory/...``).
        sha: The commit L0/L1/L2 validated — the object actually pushed;
            the branch name is only the remote label it lands on.
        created: Branch names this run created; anything else is refused.
            The accept-release path (F-72 R2-F1 guard 2) passes the
            branch it read from the task's links — the LEASE, not the
            creation memory, is that push's real guard.
        default_branch: ``repo.default_branch`` — never pushed.
        lease_sha: When set, the push is a release (F-72 R2-F1 guard 2):
            a force-push allowed ONLY if the remote ref still holds
            exactly ``lease_sha`` (``--force-with-lease``) — a concurrent
            push between the owner's acceptance and the release refuses
            instead of overwriting it.
        base_sha: The commit the published range grows from. When set,
            the credential check over every commit the push publishes
            runs here, right before the push (:func:`check_push_commits`,
            F-121 AC-3). The orchestrator names it on every push; a
            caller that leaves it out publishes unscanned.

    Raises:
        PushRefused: See :func:`check_branch`, or ``sha`` isn't a full
            object name; raised before git runs. Also the commit fence
            (:func:`check_push_commits`): a published commit carries a
            credential, or the range could not be read — nothing pushed.
        PublishError: The push failed (including a lease mismatch — the
            remote moved), or the remote ref did not read back as exactly
            ``sha`` (the publish is unconfirmed and no PR may be opened
            about it). A call that exceeds its timeout raises
            :class:`RemoteCallTimeout` (a PublishError) — the run lease
            is never held open by a hung remote (F-45 AC-3).
    """
    ref = check_branch(branch, created=created, default_branch=default_branch)
    if not _SHA_RE.match(sha or ""):
        raise PushRefused(
            f"refusing to push {branch!r}: the validated commit must be a full "
            f"sha, got {sha!r}"
        )
    if lease_sha is not None and not _SHA_RE.match(lease_sha):
        raise PushRefused(
            f"refusing to push {branch!r}: the lease must be a full sha, "
            f"got {lease_sha!r}"
        )
    if base_sha is not None:
        # F-121 AC-3: the last gate before any push. L0 runs the same
        # scan on every round; this covers the pushes that happen
        # without one behind them, and holds on its own if L0 missed it.
        check_push_commits(repo, base_sha, sha)
    if lease_sha is not None:
        # F-75: a leased push (a CI fix round's update, or the accept
        # release) REFUSES before any git push when the remote ref no
        # longer holds exactly ``lease_sha`` — someone pushed or
        # force-pushed under the wait. The --force-with-lease below is
        # the atomic guard against the check-then-push race; this
        # pre-check makes the refusal a deterministic PushRefused (the
        # publish's own refusal class) instead of a bare git failure
        # reading as orchestrator_error.
        probe = remote_call(
            ["git", *GIT_HARDENING, "-C", str(repo), "ls-remote", remote_url,
             ref],
            what=f"lease pre-check of {ref}",
        )
        if probe.returncode != 0:
            raise PublishError(
                f"could not check {ref} before the leased push (ls-remote "
                f"failed): {probe.stderr.strip()[:300]}"
            )
        # R1-S3: ls-remote PATTERNS match on a ref's trailing components
        # (``refs/heads/x/refs/heads/<branch>`` matches too) — pick the
        # line whose ref equals ``ref`` EXACTLY; no match reads as
        # "nothing".
        got = ""
        for line in probe.stdout.splitlines():
            line_sha, _, line_ref = line.partition("\t")
            if line_ref.strip() == ref:
                got = line_sha.strip()
                break
        if got != lease_sha:
            raise PushRefused(
                f"refusing the leased push of {branch!r}: the remote ref "
                f"holds {got or 'nothing'}, not the leased commit "
                f"{lease_sha[:12]} — someone pushed to the branch since it "
                "was last read; refusing instead of overwriting"
            )
    argv = [
        "git", *GIT_HARDENING, "-C", str(repo), "push", "--no-follow-tags",
        "--porcelain",
    ]
    if lease_sha is not None:
        argv.append(f"--force-with-lease={ref}:{lease_sha}")
    argv += [remote_url, f"{sha}:{ref}"]
    proc = remote_call(argv, what=f"git push of {ref}")
    if proc.returncode != 0:
        raise PublishError(f"git push of {ref} failed: {proc.stderr.strip()[:1000]}")
    probe = remote_call(
        ["git", *GIT_HARDENING, "-C", str(repo), "ls-remote", remote_url, ref],
        what=f"ls-remote readback of {ref}",
    )
    if probe.returncode != 0:
        raise PublishError(
            f"could not confirm {ref} on the remote (ls-remote failed): "
            f"{probe.stderr.strip()[:500]}"
        )
    fields = probe.stdout.split()
    got = fields[0] if fields else ""
    if got != sha:
        raise PublishError(
            f"remote {ref} reads {got or 'absent'}, not the validated commit "
            f"{sha}: refusing to open a PR about an unconfirmed publish"
        )


def github_slug(remote_url: str) -> str:
    """``owner/repo`` from a GitHub remote URL.

    Raises:
        PublishError: The remote isn't a GitHub URL.
    """
    match = _GITHUB_REMOTE.match(remote_url.strip())
    if not match:
        raise PublishError(f"cannot open a PR: {remote_url!r} is not a GitHub remote")
    return match.group("slug")


# F-92 AC-1: the escalation label as the factory creates it on a repo
# that does not carry it yet. An existing label (the owner's colour and
# description) is never touched: no --force, ever.
ESCALATION_LABEL_DESCRIPTION = (
    "Software Factory: a parked run's work, kept as a draft PR for the "
    "owner's judgement"
)
ESCALATION_LABEL_COLOR = "d93f0b"

# gh's refusal for a label the repo already carries (gh 2.x
# pkg/cmd/label/create.go: 'label with name "<name>" already exists; use
# `--force` to update its color and description'). GitHub matches label
# names case-insensitively, so a label differing only in case answers the
# same way — and gh pr create --label resolves it the same way.
_LABEL_EXISTS = re.compile(r"already exists", re.IGNORECASE)


def gh_label_ensure(gh: str, slug: str, label: str) -> None:
    """Make sure ``label`` exists on ``slug`` (F-92 AC-1).

    ``gh label create`` with a fixed description and colour, through
    :func:`remote_call` (prompt-disabled, time-bounded). "Already exists"
    is success; ``--force`` is never passed, so an owner's existing label
    is never overwritten.

    Raises:
        PublishError: The create failed for any other reason (permissions,
            network) — or :class:`RemoteCallTimeout` (a PublishError) when
            it hung. The message names the label step.
    """
    proc = remote_call(
        [gh, "label", "create", label, "--repo", slug,
         "--description", ESCALATION_LABEL_DESCRIPTION,
         "--color", ESCALATION_LABEL_COLOR],
        env_extra=GH_NET_ENV, what=f"gh label create {label} ({slug})",
    )
    if proc.returncode == 0 or _LABEL_EXISTS.search(proc.stderr or ""):
        return
    raise PublishError(
        f"gh label create {label} failed before the PR could be opened "
        f"(the PR must carry the label): {proc.stderr.strip()[:500]}"
    )


def gh_pr_create(pr: PullRequest, *, gh_bin: Path | str | None = None) -> str:
    """Open the PR with ``gh pr create`` and return its URL.

    The body travels through a temp file outside every clone (argv has a
    size limit and shows up in ``ps``).

    Raises:
        PushRefused: ``pr.head`` is not a factory branch or is the base, or
            the title or body's free text carries an AI-attribution
            pattern (:func:`check_pr_text` — F-42 AC-2, review finding 2:
            fenced blocks are skipped, and the orchestrator already
            refused before the push; this is the seam's backstop, before
            gh runs).
        PublishError: gh is missing or fails. gh runs prompt-disabled
            (``GH_PROMPT_DISABLED=1`` + ``GIT_TERMINAL_PROMPT=0``) and
            time-bounded through :func:`remote_call` (F-45 AC-3): an auth
            prompt or a hung API cannot hold the run lease.
    """
    if pr.head == pr.base or not _BRANCH_RE.match(pr.head):
        raise PushRefused(f"refusing to open a PR from {pr.head!r} into {pr.base!r}")
    check_pr_text(pr.title, pr.body)
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError("gh is not installed: the factory opens PRs with `gh pr create`")
    slug = github_slug(pr.remote)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(pr.body)
        body_path = Path(fh.name)
    # F-72 AC-3: a draft PR (the escalation shape) and its one label.
    # gh refuses --label for a label the repo does not carry, so F-92
    # AC-1 makes sure the label exists first (gh_label_ensure); a label
    # that cannot be created raises here, BEFORE gh pr create, and the
    # escalation lands pr_create_failed naming the label step — the
    # label is part of the contract, never silently skipped.
    flags = ["--draft"] if pr.draft else []
    if pr.label:
        flags += ["--label", pr.label]
    try:
        if pr.label:
            gh_label_ensure(gh, slug, pr.label)
        proc = remote_call(
            [
                gh, "pr", "create", "--repo", slug, "--base", pr.base, "--head", pr.head,
                "--title", pr.title, "--body-file", str(body_path), *flags,
            ],
            env_extra=GH_NET_ENV, what=f"gh pr create ({pr.head} into {pr.base})",
        )
    finally:
        body_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise PublishError(f"gh pr create failed: {proc.stderr.strip()[:1000]}")
    urls = re.findall(r"https://\S+/pull/\d+", proc.stdout)
    if not urls:
        raise PublishError(f"gh pr create printed no PR URL: {proc.stdout.strip()[:500]}")
    return urls[-1]


def gh_pr_head_sha(pr_url: str, *, gh_bin: Path | str | None = None) -> str:
    """The PR's current head commit SHA, from GitHub (F-72 AC-4).

    The accept path re-runs L0 on the EXACT head the owner judged — and
    re-reads it before publishing, so a force-push between the confirm
    and the re-run voids the waiver instead of validating a different
    commit than the one the evidence covered.

    Raises:
        PublishError: gh is missing, the lookup failed, or the answer
            carried no usable ``headRefOid`` — an unknown head is never
            guessed (the F-45 rule).
    """
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError(
            "cannot read the PR head: gh is not installed (F-72 recover "
            "checks the exact head SHA with `gh pr view`)"
        )
    proc = remote_call(
        [gh, "pr", "view", pr_url, "--json", "headRefOid"],
        env_extra=GH_NET_ENV, what=f"gh pr view head ({pr_url})",
    )
    if proc.returncode != 0:
        raise PublishError(
            f"cannot read the head of {pr_url}: {proc.stderr.strip()[:300]}"
        )
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        doc = None
    sha = doc.get("headRefOid") if isinstance(doc, dict) else None
    if not isinstance(sha, str) or not _SHA_RE.match(sha.strip()):
        raise PublishError(
            f"gh pr view {pr_url} printed no usable headRefOid "
            f"(stdout {proc.stdout[:200]!r}): the head is unresolvable, "
            "never guessed"
        )
    return sha.strip()


def gh_pr_ready(pr_url: str, *, gh_bin: Path | str | None = None) -> None:
    """Mark a draft PR ready for review (F-72 AC-4 — the accept path's
    final act; the escalation PR becomes a normal in_review PR)."""
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError(
            "cannot mark the PR ready: gh is not installed (F-72 recover)"
        )
    proc = remote_call(
        [gh, "pr", "ready", pr_url],
        env_extra=GH_NET_ENV, what=f"gh pr ready ({pr_url})",
    )
    if proc.returncode != 0:
        raise PublishError(
            f"gh pr ready failed for {pr_url}: {proc.stderr.strip()[:300]}"
        )


def gh_pr_draft(pr_url: str, *, gh_bin: Path | str | None = None) -> None:
    """Convert an open PR to a draft (``gh pr ready --undo``) — F-75's
    ``ci_failed`` exit: the run's own PR stays open for the owner, but
    visibly not-ready-for-review while its CI is red.

    Raises:
        PublishError: gh is missing or the call failed (a PR already in
            draft also answers non-zero — the caller's note names it; a
            failed conversion never loses the PR).
    """
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError(
            "cannot convert the PR to a draft: gh is not installed (F-75)"
        )
    proc = remote_call(
        [gh, "pr", "ready", pr_url, "--undo"],
        env_extra=GH_NET_ENV, what=f"gh pr ready --undo ({pr_url})",
    )
    if proc.returncode != 0:
        raise PublishError(
            f"converting {pr_url} to a draft failed: "
            f"{proc.stderr.strip()[:300]}"
        )


def gh_pr_close(pr_url: str, *, gh_bin: Path | str | None = None) -> None:
    """Close a PR (F-72 AC-4 — the reject path's act on the escalation
    PR; closing is the owner's rejection, never a merge)."""
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError(
            "cannot close the PR: gh is not installed (F-72 recover)"
        )
    proc = remote_call(
        [gh, "pr", "close", pr_url],
        env_extra=GH_NET_ENV, what=f"gh pr close ({pr_url})",
    )
    if proc.returncode != 0:
        raise PublishError(
            f"gh pr close failed for {pr_url}: {proc.stderr.strip()[:300]}"
        )


def gh_pr_edit(pr_url: str, body: str, *, gh_bin: Path | str | None = None) -> None:
    """Replace a PR's body (``gh pr edit --body-file``) — F-82 AC-1: a
    CI fix round's leased update refreshes the body to that round's
    findings, so the PR never carries the round-before's story over a
    head it no longer holds.

    The body travels through a temp file outside every clone, exactly
    as :func:`gh_pr_create` carries it (argv limits, ``ps``).

    Raises:
        PublishError: gh is missing or the call failed. The caller
            treats a failed refresh as best-effort (the branch update is
            the substance; the old body stays and the trace names the
            failure) — never as a reason to park a task whose CI is
            already running on the new head.
    """
    gh = str(gh_bin) if gh_bin else shutil.which("gh")
    if not gh:
        raise PublishError(
            "cannot edit the PR body: gh is not installed (F-82)"
        )
    # The same backstop gh_pr_create runs (the title is not edited, so
    # only the body's free text is judged): a fence the body built
    # cannot have lost between the push and the edit, but the seam is
    # cheap and independent by design.
    check_pr_text("", body)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(body)
        body_path = Path(fh.name)
    try:
        proc = remote_call(
            [gh, "pr", "edit", pr_url, "--body-file", str(body_path)],
            env_extra=GH_NET_ENV, what=f"gh pr edit body ({pr_url})",
        )
    finally:
        body_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise PublishError(
            f"gh pr edit failed for {pr_url}: {proc.stderr.strip()[:300]}"
        )
