"""The owner-held approval ledger (F-63).

Approval truth moves out of the repos the factory works on and into a
file no repo or session can write: ``<factory_root>/approvals/
<project>.jsonl``, append-only and hash-chained exactly the way
:mod:`factory.progress` chains, validated line by line against
``factory/data/schema/approvals.schema.json`` on every load (the F-02
rule). A rewritten, reordered, malformed or foreign-project line refuses
the load with the line named; nothing under ``approvals/`` is inside any
sandbox's read or write surface (the factory root itself is denied both
ways by :func:`factory.sandbox.build_settings`).

Two kinds of entry:

* ``task`` — the owner approved THIS contract: the task id plus
  :func:`factory.contract.contract_hash` over the whole contract minus
  the lifecycle fields the factory itself writes after approval. The
  factory acts on a task only while its current hash matches an entry.
* ``profile`` — the owner approved the profile's security-relevant
  content, hashed per group so a refusal can name exactly what changed.
  No session or gate runs under content that doesn't match the latest
  profile entry (:func:`require_profile_approval`).

Known properties (fail-safe, stated): the hash chain detects a rewrite
of any line except the last (nothing chains to the last line's content);
tail truncation only ever REMOVES approvals, which demotes or refuses —
never widens. The chain is integrity-of-record against corruption and
transit, not a signature; the security boundary is the file's location,
writable only by the owner's own machine user.

Eval and rehearsal fixtures (factory-owned profiles defined in factory
source, changeable only by a reviewed PR — the same trust chain as the
schema consts) record their own approval via
:func:`ensure_fixture_profile_approval`; no production path calls it.
The fixture root DEFAULTS to the real factory root (``~/factory`` — the
owner's ``factory eval`` writes there by design), so the append REFUSES
to land a fixture entry in any ledger that already holds owner entries
(:attr:`ApprovalLedger.FIXTURE_APPROVER`): a future client named like a
fixture cannot have its latest owner approval superseded by a fixture
entry, and owner ledgers stay owner-only.
"""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
from pathlib import Path

from factory.contract import (
    SCHEMA_DIR,
    ContractError,
    contract_hash,
    validate_against_schema,
)
from factory.progress import ProgressLog, ProgressLogError
from factory.runs import FACTORY_ROOT_DEFAULT, project_component
from factory.state import now_iso

# The security-relevant profile content AC-2 covers: group name -> the
# key path it is read from. A missing key hashes as null, so REMOVING a
# group is a change. F-59 adds "data_owner", "provider",
# "providers_allowed" and "seat_providers" (its work order says so: the
# provider choice is the owner's); an approval that predates a new group
# never matches it — re-approval, never silent acceptance.
PROFILE_SECURITY_GROUPS: dict[str, tuple[str, ...]] = {
    "commands": ("commands",),
    "sentinels": ("sentinels",),
    "network_allowlist": ("network_allowlist",),
    "docs_allowlist": ("docs_allowlist",),
    "sandbox": ("sandbox",),
    # F-59 AC-1: the goal-level core — a client repo flipping itself to
    # self, changing provider kind/region/base_url/models, widening its
    # allowed list or re-pointing a seat refuses the run until the owner
    # re-approves, through this group mechanism (not a new one).
    "data_owner": ("data_owner",),
    "provider": ("provider",),
    "providers_allowed": ("providers_allowed",),
    "seat_providers": ("seat_providers",),
    # F-100 AC-3: the stack a project runs and the client's recorded
    # restriction answer are owner-approved security content — a client
    # repo moving itself to a freer stack (or editing its recorded
    # answer) re-approval-gates the profile.
    "model_stack": ("model_stack",),
    "model_restrictions": ("model_restrictions",),
    "repo.remote": ("repo", "remote"),
    # R1 fix 1: repo.path decides WHICH checkout every run clones
    # (orchestrator → create_run's source). Unapproved, an approved
    # profile could point at another client's repo — sessions over its
    # code, its history pushed under this project's approved remote.
    # Hashed on the EXPANDED+RESOLVED absolute path so ~/x and
    # /Users/<u>/x are one approval and no spelling change dodges it.
    "repo.path": ("repo", "path"),
    "repo.default_branch": ("repo", "default_branch"),
    "repo.branch_protection": ("repo", "branch_protection"),
    # F-71 AC-3: the budget floor is the owner's own spending policy —
    # changing it re-approval-gates every profile (a floor is what a
    # paid run starves against).
    "budget_floor": ("budget_floor",),
    "paths.protected": ("paths", "protected"),
    "paths.risk": ("paths", "risk"),
    # F-65 AC-4: the generated-file list widens every task's effective
    # scope (an L0 allowance), so it is owner-approved content like the
    # protected list — through the same F-63 group mechanism, not its
    # own.
    "paths.generated": ("paths", "generated"),
    "live_checks": ("live_checks",),
    "toolkit": ("toolkit",),
    # F-126 AC-4: which gate rules observe and which enforce is the
    # owner's word — promoting a rule is a profile change that needs
    # the profile re-approved, never a run's, a session's or a command's.
    "gates": ("gates",),
    # F-127 AC-3: reliability checklist items enter only through the
    # owner's profile change, re-approval-gated like every other policy.
    "checklist": ("checklist",),
    # F-128 AC-1: the project's end-to-end verify declaration is owner-
    # approved security content — changing the command, health check,
    # timeout, evidence paths or protected scenario files needs re-approval.
    "verify": ("verify",),
}

_APPROVALS_SCHEMA = SCHEMA_DIR / "approvals.schema.json"


class ApprovalLedgerError(ContractError):
    """The approval ledger is corrupt, foreign or unapproved. The message
    is for humans and names the offending line or group."""


def _canonical(value) -> str:
    """Canonical JSON for hashing: sorted keys, fixed separators, literal
    non-ASCII (:func:`factory.contract.canonical_json` shape plus
    ``ensure_ascii=False`` so every script's entries hash identically to
    their rendered form)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _group_hash(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _verify_digest(verify: dict) -> str:
    """SHA-256 of a ``verify`` declaration's canonical content (F-128 AC-4).

    THE one place a verify-check record and the lookup that admits enforce
    mode agree on the key: the command, the health check, the timeout, the
    evidence paths and the scenario files together, so changing any of
    them needs a new ``factory verify-check``. Two copies of this rule
    could drift apart (a record written under one, read under the other).
    """
    return _group_hash({
        "command": verify.get("command"),
        "health_check": verify.get("health_check"),
        "timeout_sec": verify.get("timeout_sec"),
        "evidence": list(verify.get("evidence") or []),
        "files": list(verify.get("files") or []),
    })


# Groups whose value is a filesystem path: hashed (and rendered) on the
# expanded, resolved absolute form, so a spelling change cannot force or
# dodge re-approval (R1 fix 1).
_PATH_GROUPS = ("repo.path",)


def _group_value(profile: dict, path: tuple[str, ...]) -> object:
    value: object = profile
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def profile_group_hashes(profile: dict) -> dict[str, str]:
    """Hash each security-relevant group of the (already loaded and
    defaulted) profile.

    The SAME in-memory dict that builds settings and runs gates is what
    gets hashed — callers load once, check once, and never re-read the
    file (the TOCTOU rule). A missing key hashes as ``null``'s digest, so
    removing a key is a change distinct from empty content. Path groups
    (``repo.path``) hash their expanded+resolved absolute form.
    """
    hashes: dict[str, str] = {}
    for group, path in PROFILE_SECURITY_GROUPS.items():
        value = _group_value(profile, path)
        if group in _PATH_GROUPS and isinstance(value, str):
            value = str(Path(value).expanduser().resolve())
        hashes[group] = _group_hash(value)
    return hashes


class ApprovalLedger(ProgressLog):
    """One project's append-only, hash-chained approval ledger.

    Reuses :class:`factory.progress.ProgressLog`'s chaining and append
    mechanism (numbered entries, ``prev`` digests, flock + fsync) rather
    than forking a second one; what this subclass adds is the per-line
    schema validation and the project binding on load, plus the
    task/profile match rules.
    """

    def __init__(self, path: Path | str, project: str) -> None:
        super().__init__(path)
        self.project = project_component(project)

    @classmethod
    def for_project(
        cls, factory_root: Path | str | None, project: str
    ) -> "ApprovalLedger":
        """The canonical ledger location: ``<root>/approvals/<project>.jsonl``
        (``None`` means the default factory root, ``~/factory``)."""
        root = Path(factory_root) if factory_root else FACTORY_ROOT_DEFAULT
        return cls(root / "approvals" / f"{project_component(project)}.jsonl",
                   project)

    def _read(self) -> "tuple[list[dict], str]":
        """Chain-verify (the progress mechanism), then schema-validate
        every line and check the project binding — the line named. The
        progress layer's chain failures surface as the ledger's own
        error type so consumers catch one thing."""
        try:
            entries, prev = super()._read()
        except ProgressLogError as exc:
            raise ApprovalLedgerError(str(exc)) from exc
        for number, record in enumerate(entries, start=1):
            try:
                validate_against_schema(record, _APPROVALS_SCHEMA,
                                        f"{self.path}: line {number}")
            except ContractError as exc:
                raise ApprovalLedgerError(str(exc)) from exc
            if record.get("project") != self.project:
                raise ApprovalLedgerError(
                    f"{self.path}: line {number} approves project "
                    f"{record.get('project')!r} but this ledger is "
                    f"{self.project!r} — a ledger copied from another "
                    "project's approvals refuses to load"
                )
        return entries, prev

    def entries(self) -> "list[dict]":
        """All entries, oldest first, chain- and schema-verified.

        Takes a SHARED lock on the ledger's lock file so a concurrent
        append (an owner approving while a run reads) can never be
        observed half-written: the writer holds the exclusive lock across
        its write+fsync. A missing lock file (no append has ever run) is
        not an error — an empty or absent ledger is the no-approvals
        state every consumer handles.
        """
        if not self.path.exists():
            return []
        lock = self.path.with_name(self.path.name + ".lock")
        if not lock.exists():
            # No writer has ever locked: nothing can be mid-append.
            return self._read()[0]
        with lock.open("r") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                return self._read()[0]
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # ------------------------------------------------------------ matching --

    def has_contract(self, task_id: str, chash: str) -> bool:
        """Whether the owner ever approved this exact contract of this
        task (any matching entry — re-approvals append, never replace)."""
        return any(
            record.get("kind") == "task"
            and record.get("task_id") == task_id
            and record.get("contract_hash") == chash
            for record in self.entries()
        )

    def latest_profile_approval(self) -> "dict | None":
        """The newest ``profile`` entry (None when none exists). The
        latest entry defines the approved state: groups changed since it
        are named in the refusal, and reverting to an older approved
        shape still needs a fresh approval — fail closed."""
        latest = None
        for record in self.entries():
            if record.get("kind") == "profile":
                latest = record
        return latest

    # ------------------------------------------------------------- writers --

    # F-63 R2-3: fixture approvals (the eval/rehearsal helpers) never
    # mix into a ledger holding owner entries. The fixture paths default
    # to the REAL factory root (~/factory) — an owner ledger there must
    # not gain (or be superseded by) a factory-fixture entry.
    FIXTURE_APPROVER = "factory-fixture"

    def _append(self, entry: dict) -> dict:
        """Append one entry, mapping the progress log's failures to the
        ledger's own error type and refusing a fixture approval into an
        owner ledger."""
        if entry.get("approved_by") == self.FIXTURE_APPROVER:
            existing = self.entries()
            if any(record.get("approved_by") != self.FIXTURE_APPROVER
                   for record in existing):
                raise ApprovalLedgerError(
                    f"{self.path}: refusing to append a factory-fixture "
                    "approval into a ledger that holds OWNER approvals — "
                    "fixture approvals (eval/rehearsal) may only land in "
                    "their own fresh ledger; give the fixture its own "
                    "--factory-root"
                )
        try:
            return self.append(entry)
        except ProgressLogError as exc:
            raise ApprovalLedgerError(str(exc)) from exc

    def record_task_for(self, task: dict, *, approved_by: str = "owner",
                        approved_at: str | None = None) -> dict:
        """Record approval of this task's CURRENT contract (hash computed
        here, over the whole contract minus the lifecycle fields)."""
        return self._append({
            "kind": "task",
            "project": self.project,
            "task_id": task["id"],
            "contract_hash": contract_hash(task),
            "approved_by": approved_by,
            "approved_at": approved_at or now_iso(),
        })

    def record_profile_for(self, profile: dict, *,
                           approved_by: str = "owner") -> dict:
        """Record approval of the profile's security-relevant content
        (the SAME loaded-and-defaulted dict the run will use).

        F-66 AC-2: the entry also records the profile's repo path
        (expanded+resolved, exactly the form the ``repo.path`` security
        group hashes), so ``factory doctor`` can enumerate every
        onboarded repo from the ledger alone. Approvals that predate
        the field lack it; doctor names the re-approval owed."""
        repo_path = (profile.get("repo") or {}).get("path") \
            if isinstance(profile.get("repo"), dict) else None
        entry = {
            "kind": "profile",
            "project": self.project,
            "groups": profile_group_hashes(profile),
            "approved_by": approved_by,
            "approved_at": now_iso(),
        }
        if isinstance(repo_path, str) and repo_path:
            entry["repo_path"] = str(
                Path(repo_path).expanduser().resolve()
            )
        return self._append(entry)

    # ------------------------------------------------- F-72 escalation waivers --

    def record_escalation_waiver(self, task: dict, *, escalation: str,
                                 sha: str, evidence: str, approved_by: str,
                                 contract_hash_value: str,
                                 released_sha: str | None = None) -> dict:
        """Record the owner's acceptance of ONE escalation class on ONE
        exact PR head SHA (F-72 AC-4).

        The waiver is keyed by ``(task_id, escalation, sha)`` — a
        different SHA, a different class, or a second escalation class on
        the same SHA is NOT waived — and pins the contract hash the
        acceptance judged, so a contract changed since the escalation is
        a different acceptance question. Idempotent per key: an
        identical waiver (a re-run after a crash mid-accept) appends
        nothing new.

        ``released_sha`` (F-72 R2-F1 guard 2): the clean commit the
        accept RELEASED (same parent, same tree, no ``[skip ci]``,
        lease-pushed). A later waiver entry carries it so the F-26 sweep
        matches the branch's new head against the acceptance; any OTHER
        new commit matches neither and voids it.
        """
        entry = {
            "kind": "escalation_waiver",
            "project": self.project,
            "task_id": task["id"],
            "escalation": escalation,
            "sha": sha,
            "evidence": evidence.strip(),
            "contract_hash": contract_hash_value,
            "approved_by": approved_by,
            "approved_at": now_iso(),
        }
        if released_sha is not None:
            entry["released_sha"] = released_sha
        return self._append(entry)

    def has_escalation_waiver(self, task_id: str, escalation: str,
                              sha: str, *,
                              contract_hash_value: str | None = None) -> bool:
        """Whether the owner ever accepted THIS exact (task, escalation,
        SHA) waiver — with the released SHA (F-72 R2-F1 guard 2) accepted
        as the same acceptance. With ``contract_hash_value``, the entry
        must also have judged exactly that contract — a contract changed
        since the escalation is not covered by the old acceptance."""
        for record in self.entries():
            if not (record.get("kind") == "escalation_waiver"
                    and record.get("task_id") == task_id
                    and record.get("escalation") == escalation
                    and sha in (record.get("sha"), record.get("released_sha"))):
                continue
            if (contract_hash_value is not None
                    and record.get("contract_hash") != contract_hash_value):
                continue
            return True
        return False

    def record_verify_check(self, verify: dict, *, sha: str, runs: int,
                            passed: int, approved_by: str = "owner") -> dict:
        """Record one owner-run ``factory verify-check`` result (F-128 AC-4)."""
        digest = _verify_digest(verify)
        entry = {
            "kind": "verify_check",
            "project": self.project,
            "verify_digest": digest,
            "verify_command": str(verify.get("command") or ""),
            "sha": sha,
            "runs": int(runs),
            "passed": int(passed),
            "all_passed": bool(runs >= 1 and passed == runs),
            "approved_by": approved_by,
            "approved_at": now_iso(),
        }
        return self._append(entry)

    def has_passing_verify_check(self, verify: dict) -> bool:
        """Whether the ledger holds an all-pass verify-check for this exact
        verify declaration (F-128 AC-4)."""
        digest = _verify_digest(verify)
        for record in self.entries():
            if (record.get("kind") == "verify_check"
                    and record.get("verify_digest") == digest
                    and record.get("all_passed") is True
                    and isinstance(record.get("runs"), int)
                    and record["runs"] >= 1
                    and record.get("passed") == record["runs"]):
                return True
        return False


def changed_groups(profile: dict, approval: dict) -> "list[str]":
    """The security groups whose current hash differs from the approval's
    (empty when the approval covers the profile exactly)."""
    current = profile_group_hashes(profile)
    approved = approval.get("groups") or {}
    return [group for group in current if approved.get(group) != current[group]]


# F-68: the one record of the ledger-to-repo reading (extracted from
# doctor.factory_report, which keeps its own reporting policy — findings,
# symlink handling, dedup — and now CONSUMES this instead of reading the
# ledger itself; the lifecycle dashboard consumes it too, with a stricter
# acceptance policy of its own). One read, two consumers, no drift.
@dataclasses.dataclass(frozen=True)
class LedgerRepo:
    """One project's ledger-to-repo fact (F-66 AC-2's enumeration).

    ``repo_path`` is the LAST profile approval's recorded path (None
    when the ledger holds no profile approval, or the approval predates
    the F-66 field). ``error`` is the ledger's refusal message when the
    file will not load — a hand-edited, truncated or foreign ledger; in
    that state ``repo_path`` is None and the error is the fact. Both
    consumers treat an error as "this project's repo is unknown".
    """

    project: str
    ledger_file: Path
    repo_path: "str | None"
    error: "str | None"


def recorded_repos(factory_root: "Path | str | None") -> "list[LedgerRepo]":
    """Every repo the approval ledger records, one record per ledger
    file under ``<factory_root>/approvals/`` in sorted name order.

    The reading only: for each ledger, the last ``profile`` entry's
    ``repo_path`` (exactly what doctor extracted before F-68). What a
    consumer DOES with a recorded path is the consumer's policy — doctor
    reports on the target and reads through symlinks with a finding; the
    lifecycle dashboard refuses anything the writer would not have
    written. Read-only: nothing is written, created or locked beyond
    the loader's shared read lock.
    """
    from factory.runs import ProjectSlugError

    root = Path(factory_root) if factory_root else FACTORY_ROOT_DEFAULT
    out: "list[LedgerRepo]" = []
    ledger_dir = root / "approvals"
    if not ledger_dir.is_dir():
        return out
    for ledger_file in sorted(ledger_dir.glob("*.jsonl")):
        project = ledger_file.stem
        repo_path = None
        error = None
        try:
            ledger = ApprovalLedger(ledger_file, project)
            approvals = [entry for entry in ledger.entries()
                         if entry.get("kind") == "profile"]
            repo_path = (approvals[-1].get("repo_path")
                         if approvals else None)
        except (ApprovalLedgerError, ProjectSlugError, OSError) as exc:
            # ProjectSlugError: a ledger file whose stem is not a project
            # slug (a hand-dropped file) refused to load like any other
            # unreadable ledger — doctor used to crash on it; both
            # consumers now see it as the fact it is.
            error = str(exc)
        out.append(LedgerRepo(project, ledger_file, repo_path, error))
    return out


def require_profile_approval(profile: dict, factory_root: Path | str, *,
                             origin: str = "profile") -> None:
    """Refuse unless the latest profile approval covers this profile.

    Args:
        profile: The loaded, defaulted profile mapping — the SAME dict the
            caller will build settings and run gates from (hash-once,
            never re-read: the TOCTOU rule).
        factory_root: Where ``approvals/`` lives.
        origin: Name for the refusal message (the profile's path).

    Raises:
        ApprovalLedgerError: No profile approval is on record, or the
            groups that changed since the latest one are named in the
            message. Also raised when the ledger itself refuses to load.
    """
    ledger = ApprovalLedger.for_project(factory_root, profile["name"])
    approval = ledger.latest_profile_approval()
    if approval is None:
        raise ApprovalLedgerError(
            f"{origin}: no profile approval on record for project "
            f"{profile['name']!r} — run `factory approve --profile` once "
            "so the owner has seen the security-relevant content (commands, "
            "sentinels, network/docs allowlists, sandbox, repo, paths, "
            "live_checks, toolkit, provider, data_owner)"
        )
    changed = changed_groups(profile, approval)
    if changed:
        raise ApprovalLedgerError(
            f"{origin}: the profile changed since its owner approval and "
            f"no session or gate may run under it — changed: "
            f"{', '.join(changed)}; re-approve with "
            f"`factory approve --profile`"
        )


def ensure_fixture_profile_approval(factory_root: Path | str,
                                    profile: dict) -> None:
    """Record the FACTORY-OWNED fixture profile's approval, when not
    already covered.

    Only for the in-code fixture profiles (eval's, the rehearsal's):
    their content is factory source, admitted by the same reviewed-PR
    trust chain as the schema consts. The root is whatever the
    eval/rehearsal was given (DEFAULTS to ``~/factory`` for an owner-run
    ``factory eval``) — the append itself refuses to mix a fixture entry
    into a ledger holding owner entries (R2-3), so the default root is
    safe exactly until a real client shares the fixture's project name,
    at which point the refusal names it. Production paths (``run_once``,
    the importer) call :func:`require_profile_approval` and never this.
    """
    ledger = ApprovalLedger.for_project(factory_root, profile["name"])
    approval = ledger.latest_profile_approval()
    if approval is not None and not changed_groups(profile, approval):
        return
    ledger.record_profile_for(profile, approved_by="factory-fixture")
