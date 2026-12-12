"""End-to-end project verification run (F-128).

A project may declare a ``verify`` block in ``project.yaml`` (command,
timeout_sec, health_check, evidence, optional files). After L1 passes, the
orchestrator runs it inside the same sandboxed runner on the checkout L1 just
validated, with no production credentials and the run's egress allowlist.

The rule ``verify_failed`` is registered as observable (F-126) and starts in
observe mode. In enforce mode, a run refuses before any session starts unless
the owner's approval ledger holds an all-pass ``factory verify-check`` record
for the current ``verify`` declaration.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from factory import gatemodes
from factory.approvals import ApprovalLedger, ApprovalLedgerError
from factory.egress import scrub_session_text
from factory.gates import CommandRunner, Finding

VERIFY_RULE_ID = "verify_failed"
DEFAULT_VERIFY_CHECK_RUNS = 5
_OUTPUT_CAP = 4000
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024  # 10 MiB cap per evidence file

gatemodes.register(
    gatemodes.Rule(
        id=VERIFY_RULE_ID,
        layer="verify",
        description=(
            "End-to-end verify run failed (health check, non-zero exit, "
            "timeout, or missing/stale evidence)."
        ),
    )
)


@dataclass
class VerifyResult:
    """Outcome of one end-to-end verify execution."""

    passed: bool
    failure_kind: str | None = None
    reason: str = ""
    output: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)


def _bound_output(text: str, egress_secrets: Sequence[str] = ()) -> str:
    scrubbed = scrub_session_text(text or "", egress_secrets)
    if len(scrubbed) > _OUTPUT_CAP:
        return scrubbed[:_OUTPUT_CAP] + "\n...[truncated]"
    return scrubbed


def _safe_rel_path(repo_resolved: Path, rel: str) -> tuple[Path | None, str | None]:
    """Validate ``rel`` stays inside ``repo_resolved`` with NO symlink in any component."""
    p = Path(rel)
    if not rel.strip() or p.is_absolute() or ".." in p.parts:
        return None, f"verify evidence path {rel!r} is outside the checkout"
    cur = repo_resolved
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            return None, f"verify evidence path {rel!r} traverses a symlink at {part!r} (refused)"
    try:
        cur.resolve().relative_to(repo_resolved)
    except ValueError:
        return None, f"verify evidence path {rel!r} resolves outside the checkout"
    return cur, None


_KEEP_DIRS = frozenset({".git", ".venv", ".home", ".tmp"})


def _snapshot_tree(repo_resolved: Path) -> set[Path]:
    """Snapshot all paths under ``repo_resolved``, skipping git/venv/scratch dirs."""
    paths: set[Path] = set()
    for root, dirs, files in os.walk(repo_resolved, topdown=True, followlinks=False):
        root_p = Path(root)
        if root_p == repo_resolved:
            dirs[:] = [d for d in dirs if d not in _KEEP_DIRS]
        for d in dirs:
            paths.add(root_p / d)
        for f in files:
            paths.add(root_p / f)
    return paths


def _snapshot_git(repo_resolved: Path) -> tuple[str, str | None] | None:
    """Record ``(head_sha, symbolic_ref_or_None)`` before verify runs."""
    if not (repo_resolved / ".git").exists():
        return None
    sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_resolved,
        capture_output=True,
        text=True,
        check=False,
    )
    if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
        return None
    ref_proc = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=repo_resolved,
        capture_output=True,
        text=True,
        check=False,
    )
    ref = ref_proc.stdout.strip() if ref_proc.returncode == 0 and ref_proc.stdout.strip() else None
    return sha_proc.stdout.strip(), ref


def _restore_tree(
    repo_resolved: Path,
    pre_paths: set[Path],
    git_state: tuple[str, str | None] | None = None,
) -> None:
    """Restore HEAD, index, tracked files, and remove any paths created during verify."""
    if git_state is not None:
        head_sha, head_ref = git_state
        if head_ref is not None:
            subprocess.run(
                ["git", "checkout", "-f", head_ref],
                cwd=repo_resolved,
                capture_output=True,
                check=False,
            )
        else:
            subprocess.run(
                ["git", "checkout", "-f", "--detach", head_sha],
                cwd=repo_resolved,
                capture_output=True,
                check=False,
            )
        subprocess.run(
            ["git", "reset", "--hard", head_sha],
            cwd=repo_resolved,
            capture_output=True,
            check=False,
        )
    post_paths = _snapshot_tree(repo_resolved)
    created = sorted(
        post_paths - pre_paths,
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for path in created:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


def _clear_evidence(repo_resolved: Path, evidence_paths: Sequence[str]) -> str | None:
    for rel in evidence_paths:
        target, err = _safe_rel_path(repo_resolved, rel)
        if err is not None or target is None:
            return err or f"verify evidence path {rel!r} is outside the checkout"
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
    return None


def _collect_evidence(
    repo_resolved: Path,
    evidence_paths: Sequence[str],
    start_ns: int,
    *,
    reports_dir: Path | None = None,
    run_id: str | None = None,
    attempt_no: int | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    collected: list[dict[str, Any]] = []
    store_root: Path | None = None
    if reports_dir is not None:
        tag = f"{run_id or 'verify'}-a{attempt_no if attempt_no is not None else 0}-verify"
        store_root = Path(reports_dir) / tag

    for rel in evidence_paths:
        target, err = _safe_rel_path(repo_resolved, rel)
        if err is not None or target is None:
            return [], err or f"verify evidence path {rel!r} is outside the checkout"
        if not target.exists() or not target.is_file():
            return [], f"verify evidence file missing: {rel}"
        stat = target.stat()
        if stat.st_size > MAX_EVIDENCE_BYTES:
            return [], (
                f"verify evidence file {rel!r} exceeds size cap "
                f"({stat.st_size} bytes > {MAX_EVIDENCE_BYTES} bytes)"
            )
        # Allow 50ms slack for coarse filesystem timestamp ticks; stale files
        # were already unlinked before health_check ran.
        if stat.st_mtime_ns < start_ns - 50_000_000:
            return [], f"verify evidence file is stale (older than run start): {rel}"

        data = target.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        entry: dict[str, Any] = {
            "path": rel,
            "size_bytes": len(data),
            "sha256": digest,
        }
        if store_root is not None:
            dest = store_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, dest)
            entry["stored_path"] = str(dest)
        collected.append(entry)
    return collected, None


def run_verify(
    profile: dict,
    repo: Path | str,
    runner: CommandRunner | None = None,
    *,
    egress_secrets: Sequence[str] = (),
    reports_dir: Path | str | None = None,
    run_id: str | None = None,
    attempt_no: int | None = None,
) -> VerifyResult | None:
    """Run the owner's declared ``verify`` block on ``repo``.

    Always reads ``profile.get("verify")`` from the owner-approved profile dict,
    never from ``repo/.factory/project.yaml``. Refuses to run without an
    explicit ``runner`` (fail closed — never falls back to an unsandboxed host
    shell).
    """
    verify_cfg = profile.get("verify")
    if not verify_cfg:
        return None
    if runner is None:
        raise ValueError(
            "run_verify requires an explicit runner (sandboxed_runner in production)"
        )

    repo_path = Path(repo)
    repo_resolved = repo_path.resolve()
    timeout_sec = int(verify_cfg["timeout_sec"])
    health_check = str(verify_cfg["health_check"])
    command = str(verify_cfg["command"])
    evidence_paths = list(verify_cfg["evidence"])

    exec_runner: CommandRunner = runner

    pre_paths = _snapshot_tree(repo_resolved)
    git_state = _snapshot_git(repo_resolved)
    try:
        clear_err = _clear_evidence(repo_resolved, evidence_paths)
        if clear_err is not None:
            return VerifyResult(passed=False, failure_kind="evidence_invalid", reason=clear_err)

        start_ns = time.time_ns()

        # 1. Health check must succeed before the scenario runs.
        hc = exec_runner("verify:health_check", health_check, repo_path, timeout_sec)
        if hc.timed_out:
            out = _bound_output(hc.output, egress_secrets)
            reason = f"verify health check timed out after {timeout_sec}s"
            if out:
                reason += f": {out}"
            return VerifyResult(
                passed=False, failure_kind="health_check_timeout", reason=reason, output=out
            )
        if hc.exit_code != 0:
            out = _bound_output(hc.output, egress_secrets)
            reason = f"verify health check failed (exit {hc.exit_code})"
            if out:
                reason += f": {out}"
            return VerifyResult(
                passed=False, failure_kind="health_check_failed", reason=reason, output=out
            )

        # 2. Run the verify scenario command.
        res = exec_runner("verify:command", command, repo_path, timeout_sec)
        if res.timed_out:
            out = _bound_output(res.output, egress_secrets)
            reason = f"verify command timed out after {timeout_sec}s"
            if out:
                reason += f": {out}"
            return VerifyResult(passed=False, failure_kind="timeout", reason=reason, output=out)
        if res.exit_code != 0:
            out = _bound_output(res.output, egress_secrets)
            reason = f"verify command failed (exit {res.exit_code})"
            if out:
                reason += f": {out}"
            return VerifyResult(
                passed=False, failure_kind="command_failed", reason=reason, output=out
            )

        # 3. Validate and store fresh evidence files (copied before cleanup).
        ev_list, ev_err = _collect_evidence(
            repo_resolved,
            evidence_paths,
            start_ns,
            reports_dir=Path(reports_dir) if reports_dir is not None else None,
            run_id=run_id,
            attempt_no=attempt_no,
        )
        if ev_err is not None:
            out = _bound_output(res.output, egress_secrets)
            reason = ev_err
            if out:
                reason += f" (output: {out})"
            return VerifyResult(
                passed=False, failure_kind="evidence_missing", reason=reason, output=out
            )

        return VerifyResult(
            passed=True,
            output=_bound_output(res.output, egress_secrets),
            evidence=ev_list,
        )
    finally:
        _restore_tree(repo_resolved, pre_paths, git_state)


def run_verify_after_l1(
    profile: dict,
    repo: Path | str,
    runner: CommandRunner | None,
    *,
    egress_secrets: Sequence[str] = (),
    observe: Callable[[dict], None] | None = None,
    reports_dir: Path | str | None = None,
    run_id: str | None = None,
    attempt_no: int | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    """Run verify after L1 passes and apply F-126 gate mode (observe vs enforce).

    Returns ``(verify_report, evidence)``:
    - No verify declared: ``(None, None)``
    - Verify passed: ``(None, evidence_list)``
    - Verify failed in observe mode: ``(None, None)`` (recorded via ``observe``)
    - Verify failed in enforce mode: ``({"layer": "verify", "verdict": "fail", ...}, None)``
    """
    result = run_verify(
        profile,
        repo,
        runner,
        egress_secrets=egress_secrets,
        reports_dir=reports_dir,
        run_id=run_id,
        attempt_no=attempt_no,
    )
    if result is None:
        return None, None
    if result.passed:
        return None, result.evidence
    decision = gatemodes.decide(
        profile,
        VERIFY_RULE_ID,
        result.reason,
        context=observe,
        layer="verify",
    )
    if decision == gatemodes.ENFORCE:
        finding = Finding(VERIFY_RULE_ID, result.reason)
        return (
            {
                "layer": "verify",
                "verdict": "fail",
                "findings": [
                    {
                        "id": finding.id,
                        "text": finding.text,
                        "file": finding.file,
                        "line": finding.line,
                    }
                ],
            },
            None,
        )
    return None, None


def require_verify_check(profile: dict, ledger: ApprovalLedger) -> None:
    """Refuse a run if ``verify_failed`` is in enforce mode without an all-pass
    ``factory verify-check`` record in the ledger for the current declaration."""
    verify_cfg = profile.get("verify")
    if not verify_cfg:
        return
    if gatemodes.mode_for(profile, VERIFY_RULE_ID) != gatemodes.ENFORCE:
        return
    if not ledger.has_passing_verify_check(verify_cfg):
        raise ApprovalLedgerError(
            f"verify rule '{VERIFY_RULE_ID}' is in enforce mode for "
            f"{profile['name']}, but no all-pass verify-check record exists "
            "in the approval ledger for the current verify declaration — run "
            f"`factory verify-check {profile['name']}` first"
        )


def run_verify_check(
    profile: dict,
    *,
    factory_root: Path | str,
    runs: int = DEFAULT_VERIFY_CHECK_RUNS,
    runner: CommandRunner | None = None,
    srt_bin_path: Path | None = None,
) -> dict[str, Any]:
    """Run ``profile['verify']`` N times on a fresh clone of the default branch's
    head inside the sandbox and record the result in the approval ledger."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    verify_cfg = profile.get("verify")
    if not verify_cfg:
        raise ValueError(f"project {profile.get('name')!r} declares no verify block")

    from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner
    from factory.runs import cleanup_run, create_run

    root = Path(factory_root)
    repo_src = Path(profile["repo"]["path"]).expanduser().resolve()
    default_branch = (profile.get("repo") or {}).get("default_branch", "main")
    clean = create_run(
        profile["name"],
        repo_src,
        factory_root=root,
        ref=default_branch,
    )
    try:
        gate_settings(profile, clean, root)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=clean.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        exec_runner = runner or sandboxed_runner(
            clean.root,
            clean.settings_path,
            srt_bin_path=srt_bin_path,
            profile=profile,
        )
        passed = 0
        failures: list[str] = []
        for idx in range(runs):
            res = run_verify(profile, clean.root, exec_runner)
            if res is not None and res.passed:
                passed += 1
            else:
                failures.append(f"run {idx + 1}: {res.reason if res else 'no result'}")
        ledger = ApprovalLedger.for_project(root, profile["name"])
        entry = ledger.record_verify_check(
            verify_cfg,
            sha=sha,
            runs=runs,
            passed=passed,
        )
        return {
            "project": profile["name"],
            "sha": sha,
            "runs": runs,
            "passed": passed,
            "all_passed": entry["all_passed"],
            "verify_digest": entry["verify_digest"],
            "failures": failures,
        }
    finally:
        cleanup_run(clean)
