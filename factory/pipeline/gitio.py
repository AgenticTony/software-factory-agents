"""Git by PATH for the orchestrator's code: the run clone's identity and the one-line read.

F-55 S2d, slice B: created with the share the accept round needs, `_git_out` and `_IDENTITY`;
the orchestrator and the other pipeline modules import the two from here. A leaf: it imports
no module of the S2d groups, and never the orchestrator. It does not wrap git;
:func:`factory.gates.hardened_git` does. This is the read a caller wants back as one stripped
string.
"""
from __future__ import annotations

from pathlib import Path

from factory.gates import git as hardened_git
from factory.pipeline.gatesandbox import _IDENTITY_EMAIL, _IDENTITY_NAME

# F-73: the factory's commit identity — one source for the -c arguments
# the parent commits with (_IDENTITY), the repo-local config the run
# clone gets before any session (_set_clone_identity) and the identity
# every published commit is checked against (_foreign_identities).
_IDENTITY = ("-c", f"user.name={_IDENTITY_NAME}",
             "-c", f"user.email={_IDENTITY_EMAIL}",
             "-c", "commit.gpgsign=false")


def _git_out(repo: Path, *args: str) -> str:
    return hardened_git(repo, *args).strip()
