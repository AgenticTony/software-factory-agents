"""Git by PATH for the orchestrator's code: the run clone's identity and the one-line read.

F-55 S2d, slice B: created with the share the accept round needs, `_git_out` and `_IDENTITY`;
the orchestrator and the other pipeline modules import the two from here.
F-55 S2d-1: `_fetch_sha` and `_ls_remote_heads` joined with the sweep; approve.py reads the
second from here, at call time. A leaf: it imports no module of the S2d groups, and never
the orchestrator. It does not wrap git; :func:`factory.gates.hardened_git` does. This is the
read a caller wants back as one stripped string.
F-55 S2d-3: `_commit_work` joined from the orchestrator — the one commit of a round's work.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from factory.gates import git as hardened_git
from factory.gitcmd import GIT_HARDENING
from factory.pipeline.gatesandbox import _IDENTITY_EMAIL, _IDENTITY_NAME
from factory.publish import RemoteCallTimeout, remote_call
from factory.runs import RunDir, RunError

# F-73: the factory's commit identity — one source for the -c arguments
# the parent commits with (_IDENTITY), the repo-local config the run
# clone gets before any session (_set_clone_identity) and the identity
# every published commit is checked against (_foreign_identities).
_IDENTITY = ("-c", f"user.name={_IDENTITY_NAME}",
             "-c", f"user.email={_IDENTITY_EMAIL}",
             "-c", "commit.gpgsign=false")


def _git_out(repo: Path, *args: str) -> str:
    return hardened_git(repo, *args).strip()


def _fetch_sha(repo: Path, remote: str, ref: str) -> str:
    """Fetch ``ref`` from ``remote`` (full, not blob-filtered) → its sha.

    Full on purpose: the sweep's scratch clone must be able to check out
    and merge both the new default head and the PR branch, and the clone
    is a ``--filter=blob:none`` partial whose lazy blob fetches go to the
    local source repo — which may hold neither. Two refs of full objects
    cost far less than a merge that dies mid-checkout. Runs with
    GIT_TERMINAL_PROMPT=0 and a timeout (round-3 finding 3; since F-45
    through :func:`factory.publish.remote_call`, the ONE wrapper every
    remote call shares): a private remote with an expired credential
    helper fails fast instead of hanging the run lease on a username
    prompt.
    """
    try:
        proc = remote_call(
            ["git", *GIT_HARDENING, "-C", str(repo), "fetch", "--quiet", "--no-tags",
             remote, ref],
            what=f"fetch of {ref!r} from {remote}",
        )
    except RemoteCallTimeout as exc:
        raise RunError(str(exc)) from exc
    if proc.returncode != 0:
        raise RunError(
            f"cannot fetch {ref!r} from {remote}: {proc.stderr.strip()[:500]}. "
            "The run refuses to judge an open PR against an unknown base."
        )
    return _git_out(repo, "rev-parse", "--verify", "FETCH_HEAD")



def _ls_remote_heads(remote: str, refs: tuple[str, ...]) -> dict[str, str]:
    """``{refname: sha}`` for the named refs via one ``git ls-remote``.

    An optimization seam only (round-2 finding 7): on any failure —
    including a timeout — the answer is empty and the caller falls
    through to the clone path, whose fetches remain the authoritative
    check. Runs prompt-disabled and timed through the shared
    :func:`factory.publish.remote_call` wrapper (round-3 finding 3, F-45)
    so it can never sit on a credential prompt.
    """
    try:
        proc = remote_call(
            ["git", *GIT_HARDENING, "ls-remote", remote,
             *(f"refs/heads/{ref}" for ref in refs)],
            what=f"ls-remote of {remote}",
        )
    except RemoteCallTimeout:
        return {}
    if proc.returncode != 0:
        return {}
    heads: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        sha, _, ref = line.partition("\t")
        heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def _commit_work(
    work: RunDir, branch: str, base_sha: str, message: str
) -> tuple[str | None, str | None]:
    """Commit the working tree, point the run's branch at HEAD, check out it.

    Returns:
        ``(head_sha, None)``, or ``(None, finding)`` when the agent rewrote
        history so the head no longer descends from the base.
    """
    hardened_git(work.root, "add", "-A")
    staged = subprocess.run(
        ["git", *GIT_HARDENING, "-C", str(work.root), "diff", "--cached", "--quiet"],
        capture_output=True,
    )
    if staged.returncode == 1:
        hardened_git(work.root, *_IDENTITY, "commit", "-q", "--no-verify", "-m", message)
    head = _git_out(work.root, "rev-parse", "--verify", "HEAD^{commit}")
    ancestor = subprocess.run(
        ["git", *GIT_HARDENING, "-C", str(work.root), "merge-base", "--is-ancestor",
         base_sha, head],
        capture_output=True,
    )
    if ancestor.returncode != 0:
        return None, (
            f"history_rewritten: HEAD {head[:12]} does not descend from the base "
            f"{base_sha[:12]}; the round is void"
        )
    hardened_git(work.root, "update-ref", f"refs/heads/{branch}", head)
    hardened_git(work.root, "checkout", "-q", "--force", branch)
    return head, None
