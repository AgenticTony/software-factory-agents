"""Clone manager: one disposable run dir per session (DESIGN-LOCAL-FACTORY D3).

Each session works in ``<factory_root>/runs/<project>/<run-id>/``, a
``git clone --filter=blob:none`` of the local repo (blobs stream on demand,
so clones are cheap). A warm dependency cache can be seeded into the run
dir so sessions don't pay a fresh install every time. Everything a run
produces is disposable: ``cleanup_run`` deletes the clone and its sandbox
settings without a trace.
"""

import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

FACTORY_ROOT_DEFAULT = Path.home() / "factory"

# The run-id shape (:func:`new_run_id`). The trace reader (F-30) checks its
# argument against this too, so a trace path can never be argued outside
# ``<factory_root>/trace/<project>/`` by argument spelling.
RUN_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}")

# Every git command the orchestrator runs outside the sandbox disables hooks
# and fsmonitor: a hook planted inside a run (or a stale one from a bypassed
# deny) must never execute with the orchestrator's credentials. Sessions
# inside the sandbox can't rewrite .git/hooks or .git/config either (the
# sandbox settings deny both), so this is the outer layer of the same rule.
GIT_HARDENING = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")

# F-62 AC-3: the project-slug shape. Identical to the profile schema's
# ``name`` pattern (project.schema.json) — a fullmatch here, because a
# ``^…$`` pattern alone admits a trailing newline (Python re ``$``);
# the queue loader adds this same check beside the schema for exactly
# that reason.
_PROJECT_SLUG_RE = re.compile(r"[a-z0-9-]+", re.ASCII)


class RunError(Exception):
    """A run dir cannot be created or cleaned up as requested."""


class ProjectSlugError(RunError):
    """A project name is not a slug (F-62 AC-3): a queue- or profile-
    supplied project string that would become a factory-root path
    component is refused, never sanitised — a ``../x``, an absolute
    path, ``a/b`` or a Unicode look-alike must never choose where under
    the factory root (or outside it) the factory writes or reads."""


def now_iso() -> str:
    """UTC now in the queue's timestamp style (second precision, Z).

    Public so every writer stamps timestamps identically (F-04 approval
    fields, queue ``updated_at``).
    """
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def project_component(name: str) -> str:
    """Validate ``name`` as a project path component and return it.

    THE one rule every factory-root path builder goes through (F-62
    AC-3): a component built from a project name is ``[a-z0-9-]+`` and
    nothing else (ASCII — a Cyrillic look-alike is a different string),
    checked with :func:`re.fullmatch` so a trailing newline cannot ride
    a ``^…$`` pattern's end-of-string semantics. Refuses loudly; never
    sanitises — a silent ``re.sub`` would move the write, not stop it,
    and the queue that named a bad project is state the owner must see.

    Args:
        name: The project name (from a validated profile or queue).

    Returns:
        ``name`` unchanged (it is already the safe component).

    Raises:
        ProjectSlugError: ``name`` is not a ``[a-z0-9-]+`` slug (or not
            a string at all).
    """
    if not isinstance(name, str) or not _PROJECT_SLUG_RE.fullmatch(name):
        raise ProjectSlugError(
            f"{name!r} is not a project slug (^[a-z0-9-]+$, ASCII): a "
            "project name becomes factory-root path components "
            "(runs/, sandbox/, trace/, progress/, reports/, import/), so "
            "anything else could place or read files outside the "
            "project's namespace — refused, never sanitised"
        )
    return name


def sandbox_settings_path(
    factory_root: Path | str, project: str, run_id: str
) -> Path:
    """The srt settings file of one run: ``<root>/sandbox/<project>-
    <run_id>.json`` — the single builder for the sibling every seat
    uses (create_run, the importer's repair path, the session runner's
    derivation). The project part is a validated slug (F-62 AC-3): an
    unvalidated ``f"{project}-…"`` join escapes ``sandbox/`` the moment
    the project carries a separator."""
    return (
        Path(factory_root) / "sandbox"
        / f"{project_component(project)}-{run_id}.json"
    )


@dataclass(frozen=True)
class RunDir:
    """A single session's clone plus its sibling srt settings file."""

    project: str
    run_id: str
    root: Path
    settings_path: Path


def create_run(
    project: str,
    source: Path,
    *,
    factory_root: Path | None = None,
    ref: str | None = None,
    warm_cache: Path | None = None,
    full: bool = False,
    local_fetch: list[tuple[Path | str, str]] | None = None,
) -> RunDir:
    """Clone ``source`` into a fresh run dir and return its :class:`RunDir`.

    Args:
        project: Project slug (``project.yaml`` ``name``); the run lives under
            ``<factory_root>/runs/<project>/``.
        source: Path to the local git repo to clone from.
        factory_root: Factory root (default ``~/factory``). Tests point this
            at a temp dir; production never overrides it.
        ref: Optional branch/tag/commit to detach-checkout after cloning.
        warm_cache: Optional directory copied into the run dir verbatim
            (prebuilt venv, ``node_modules``) so sessions start warm.
        full: Clone WITHOUT the blob filter (F-101). For a run dir that a
            SECOND run dir is cloned from — the accept round's work clone:
            a blobless clone cannot serve the clone's lazy blob fetches
            (a partial clone of a partial clone), so the source of a
            clone must hold its blobs. Local-only cost, owner-driven path.
        local_fetch: Optional ``(source, refspec)`` pairs fetched from a
            LOCAL repo into the fresh clone before ``ref`` resolves
            (F-101): a clone carries only the source's ``refs/heads``, so
            a commit reached only through another ref (the accept round's
            ``refs/factory/accept/<branch>``) must be fetched explicitly —
            then it resolves by ref, never by lazy-fetch luck.

    Returns:
        The created run: its ``root`` is the clone, ``settings_path`` is where
        the sandbox settings for this run belong (written by the caller).

    Raises:
        RunError: The source repo doesn't exist, or git/copy failed. The
            message names the offending step; no partial dir is kept.
    """
    root = Path(factory_root) if factory_root else FACTORY_ROOT_DEFAULT
    project = project_component(project)
    source = Path(source).resolve()
    if not (source / ".git").exists():
        raise RunError(
            f"cannot clone run for {project!r}: {source} is not a git repository"
        )

    runs_root = root / "runs"
    dest = runs_root / project / new_run_id()
    while dest.exists():  # uuid suffix makes this near-impossible; stay safe
        dest = runs_root / project / new_run_id()

    # uploadpack.allowFilter: a local file:// server refuses blob filters by
    # default, git then WARNS ("filtering not recognized by server, ignoring")
    # and silently does a full clone — every run would copy all blobs of all
    # history, defeating D3's "clones are cheap". Overriding the upload-pack
    # command turns the filter on for the local source too.
    clone_cmd = ["git", *GIT_HARDENING, "clone"]
    if not full:
        clone_cmd += [
            "--filter=blob:none",
            "--upload-pack", "git -c uploadpack.allowFilter=true upload-pack",
        ]
    result = subprocess.run(
        [*clone_cmd, source.as_uri(), str(dest)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        shape = " (unfiltered)" if full else " --filter=blob:none"
        raise RunError(
            f"git clone{shape} failed for {project!r} "
            f"from {source}: {result.stderr.strip()}"
        )

    for fetch_src, refspec in local_fetch or ():
        # F-101: local only, no timeout wrapper — a path the caller owns
        # (the work clone this run dir was just cloned from).
        result = subprocess.run(
            ["git", *GIT_HARDENING, "-C", str(dest), "fetch", "--quiet",
             "--no-tags", str(Path(fetch_src).resolve()), refspec],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            raise RunError(
                f"git fetch of {refspec!r} from {fetch_src} failed for "
                f"{project!r} run {dest}: {result.stderr.strip()}"
            )

    if ref is not None:
        # A branch name usually exists in the clone only as origin/<name>;
        # `git checkout --detach <name>` would then take the DWIM branch-
        # creation path, which rejects --detach. Resolve to a commit first.
        commit = _resolve_commit(dest, ref)
        if commit is None:
            shutil.rmtree(dest, ignore_errors=True)
            raise RunError(f"ref {ref!r} not found in clone of {source} (run {dest})")
        result = subprocess.run(
            ["git", *GIT_HARDENING, "-C", str(dest), "checkout", "--detach", commit],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            raise RunError(
                f"checkout of ref {ref!r} ({commit}) failed in run {dest}: "
                f"{result.stderr.strip()}"
            )

    if warm_cache is not None:
        _refuse_tracked_collisions(dest, warm_cache)
        try:
            # symlinks=True: prebuilt venvs/node_modules are full of links.
            # Following them aborts the run on any dangling or circular link
            # (pnpm-style `self -> ..`) and copies a venv's bin/python as a
            # full interpreter file. Links are kept as links; absolute links
            # into the cache are then retargeted into the run.
            shutil.copytree(warm_cache, dest, symlinks=True, dirs_exist_ok=True)
            _retarget_cache_links(Path(warm_cache), dest)
            _relocate_venv(Path(warm_cache), dest)
            _seed_run_excludes(dest, warm_cache)
        except OSError as exc:
            shutil.rmtree(dest, ignore_errors=True)
            raise RunError(f"warm cache copy from {warm_cache} into {dest} failed: {exc}")
    else:
        _seed_run_excludes(dest, None)

    settings_path = sandbox_settings_path(root, project, dest.name)
    return RunDir(project=project, run_id=dest.name, root=dest, settings_path=settings_path)


def cleanup_run(run: RunDir) -> None:
    """Delete the run's clone, settings file, staged runner copy
    (``<settings>-runner/``, written by the F-06 session runner), staged
    toolkit copy (``<settings>-toolkit/``, F-22), reviewer scratch
    (``<settings>-scratch/``, written by the F-09 read-only reviewer
    flow) and every fan-out sibling (``<settings>-r1.json``,
    ``<settings>-v.json`` and their runners/toolkits/scratches — F-38's
    parallel review names its per-session settings after the run's own,
    so a crash mid-fan-out leaves them for this sweep). Idempotent: a
    missing run (already cleaned, or never finished creating) is not an
    error."""
    shutil.rmtree(run.root, ignore_errors=True)
    sandbox = run.settings_path.parent
    names = {run.settings_path.name,
             run.settings_path.name + "-runner",
             run.settings_path.name + "-scratch"}
    # Only this run's own derivatives: the run id is unique (timestamp +
    # uuid), so no sibling run's settings can match the prefix. The glob
    # is the sweep: -runner, -toolkit (F-22), -scratch and every
    # per-session -r1/-v1 spelling with its own siblings all match.
    try:
        names |= {entry.name for entry in sandbox.iterdir()
                  if entry.name.startswith(run.settings_path.name + "-")}
    except OSError:
        pass  # nothing to sweep (the sandbox dir is already gone)
    for name in names:
        target = sandbox / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)


def new_run_id() -> str:
    """One run id (``<UTC-stamp>-<6 hex>``).

    ``create_run`` ids name a run dir; ids minted outside a run (F-26's
    session-less sweep escalations and recoveries) have no run dir —
    audit joins key on the id itself, and uniqueness is the contract
    (round-4 finding 6).
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def _refuse_tracked_collisions(dest: Path, warm_cache: Path) -> None:
    """Refuse a cache that would overwrite tracked files: a stray
    package-lock.json in the cache would silently mutate the checkout the
    agent is supposed to diff against (phantom lockfile changes, L0
    new_dependency escalations, cache content in the PR)."""
    tracked = subprocess.run(
        ["git", *GIT_HARDENING, "-C", str(dest), "ls-files"],
        check=True, capture_output=True, text=True,
    ).stdout
    top_tracked = {
        line.split("/", 1)[0] for line in tracked.splitlines() if line.strip()
    }
    collisions = sorted(
        {entry.name for entry in Path(warm_cache).iterdir()} & top_tracked
    )
    if collisions:
        shutil.rmtree(dest, ignore_errors=True)
        raise RunError(
            f"warm cache would overwrite tracked files in the run: "
            f"{', '.join(collisions)}"
        )


def _retarget_cache_links(cache: Path, dest: Path) -> None:
    """Point absolute symlinks that lead into the cache at the run's copy.

    A link copied verbatim with an absolute cache target would still reach
    into the cache — which the sandbox may not even let the session read.
    Relative links and links to anything outside the cache are untouched.
    """
    prefixes = sorted({str(cache), str(cache.resolve())}, key=len, reverse=True)
    for dirpath, dirnames, filenames in os.walk(dest, followlinks=False):
        for name in (*dirnames, *filenames):
            link = Path(dirpath) / name
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            if not os.path.isabs(target):
                continue
            for prefix in prefixes:
                if target == prefix or target.startswith(prefix + os.sep):
                    link.unlink()
                    os.symlink(str(dest) + target[len(prefix):], link)
                    break


def _relocate_venv(cache: Path, dest: Path) -> None:
    """Rewrite a copied venv's absolute cache paths to the run dir.

    A venv is not relocatable as-is: ``bin/*`` shebangs and ``activate``
    embed the venv's absolute path, ``pyvenv.cfg`` points at its home, and
    ``.pth`` files reference install locations. Left as the cache path,
    ``.venv/bin/pip`` executes the *cache's* interpreter and installs target
    the cache — writes the sandbox denies. The venv embeds the path it was
    *created through*, so both the given path and its resolved form (a
    symlinked cache: ``/tmp`` vs ``/private/tmp`` on macOS) are rewritten.
    Best-effort by prefix substitution; only venv-looking trees are touched.
    """
    for venv_name in (".venv", "venv"):
        venv = dest / venv_name
        if not (venv / "pyvenv.cfg").exists():
            continue
        olds = {str(cache / venv_name), str(cache.resolve() / venv_name)}
        new = str(venv)
        targets = [venv / "pyvenv.cfg"]
        bin_dir = venv / "bin"
        if bin_dir.is_dir():
            # Never rewrite through a symlink: it may point outside the run.
            targets.extend(
                p for p in bin_dir.iterdir() if p.is_file() and not p.is_symlink()
            )
        targets.extend(venv.glob("lib*/python*/site-packages/*.pth"))
        for path in targets:
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue  # binaries (symlinked interpreters) have no text to fix
            if any(old in text for old in olds):
                for old in olds:
                    text = text.replace(old, new)
                path.write_text(text)


def _seed_run_excludes(dest: Path, warm_cache: Path | None) -> None:
    """Anchor the run's scratch dirs — and the warm cache's top-level
    entries, if any — in ``.git/info/exclude``.

    Keeps a session's ``git add -A`` from committing ``node_modules`` /
    ``.venv`` when the target repo's .gitignore doesn't cover them, and —
    always — from committing the sandbox's own scratch: ``.home`` (pip/npm
    caches, Claude Code session state and transcripts) and ``.tmp``.
    Entries are anchored with a leading ``/`` so they match only at the run
    root, and the scratch entries carry NO trailing slash: a trailing slash
    matches directories only, and the reviewer seat's scratch is a SYMLINK
    (F-09 `_reviewer_scratch`) — with a slash it shows as untracked and
    ``git add -A`` would commit the dangling link. ``.git/info`` is
    sandbox-denyWritten, so the agent can't undo it.
    """
    exclude = dest / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    entries = ["/.home", "/.tmp"]
    if warm_cache is not None:
        entries += [
            f"/{entry.name}" + ("/" if entry.is_dir() else "")
            for entry in sorted(Path(warm_cache).iterdir())
        ]
    with exclude.open("a") as fh:
        fh.write("\n# factory: run scratch (seeded by create_run)\n")
        fh.write("\n".join(entries) + "\n")


def _resolve_commit(repo: Path, ref: str) -> str | None:
    """First of ``ref`` / ``origin/<ref>`` that resolves to a commit, else None."""
    for candidate in (ref, f"origin/{ref}"):
        result = subprocess.run(
            [
                "git", *GIT_HARDENING, "-C", str(repo),
                "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    return None
