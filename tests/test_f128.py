"""Contract tests for F-128: each project declares a verify run, evidence on the PR."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from _support.f128 import (
    approve_profile,
    base_profile,
    git,
    init_verify_repo,
    make_task,
    pgkill_runner,
)

from factory import gatemodes
from factory.approvals import PROFILE_SECURITY_GROUPS, ApprovalLedgerError
from factory.contract import ContractError
from factory.gates import run_command
from factory.l0 import run_l0
from factory.prbody import build_pr_body, check_pr_body
from factory.profile import load_profile
from factory.prompts import PROMPTS_DIR

# The pin's line in tests/test_f09.py: no test imports another test module
# (plain `pytest` has no `tests` package), so the pin is read as text.
_PIN_LINE = re.compile(r'IMPLEMENTER_FILE:\s*"([0-9a-f]{64})"')


def test_ac_1(tmp_path: Path):
    """AC-1: verify declaration schema-validated, scenario files protected, owner profile used."""
    from factory.verify import run_verify

    repo, base_sha = init_verify_repo(tmp_path)
    verify_cfg = {
        "command": f"{sys.executable} scripts/verify.py",
        "timeout_sec": 30,
        "health_check": f"{sys.executable} -c 'print(1)'",
        "evidence": ["evidence.txt"],
        "files": ["scripts/verify.py"],
    }
    profile_path = repo / ".factory" / "project.yaml"
    import yaml

    profile_path.write_text(
        yaml.safe_dump(base_profile(repo, verify=verify_cfg)), encoding="utf-8"
    )
    loaded = load_profile(profile_path)
    assert loaded["verify"]["command"] == verify_cfg["command"]
    assert "verify" in PROFILE_SECURITY_GROUPS

    # Invalid verify declarations must be refused at load.
    bad_cases = [
        {**verify_cfg, "evidence": ["/etc/passwd"]},
        {**verify_cfg, "evidence": ["../escape.txt"]},
        {**verify_cfg, "evidence": []},
        {**verify_cfg, "timeout_sec": 0},
        {**verify_cfg, "command": "   "},
        {**verify_cfg, "health_check": ""},
    ]
    for bad in bad_cases:
        bad_path = tmp_path / "bad.yaml"
        bad_path.write_text(
            yaml.safe_dump(base_profile(repo, verify=bad)), encoding="utf-8"
        )
        with pytest.raises(ContractError):
            load_profile(bad_path)

    # Scenario files are protected paths in L0; editing them or project.yaml refuses.
    git(repo, "checkout", "-b", "feat/t1")
    (repo / "scripts" / "verify.py").write_text("# tampered\n", encoding="utf-8")
    (repo / ".factory" / "project.yaml").write_text(
        yaml.safe_dump(
            base_profile(
                repo,
                verify={**verify_cfg, "command": f"{sys.executable} -c 'print(\"branch\")'"},
            )
        ),
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "tamper verify")
    head_sha = git(repo, "rev-parse", "HEAD")

    l0 = run_l0(loaded, repo, base_sha, head_sha, task=make_task(), runner=run_command)
    assert l0.verdict == "fail"
    assert "protected_path_touched" in l0.escalations
    touched_files = {f.file for f in l0.findings if f.id == "protected_path_touched"}
    assert "scripts/verify.py" in touched_files
    assert ".factory/project.yaml" in touched_files

    # run_verify uses the owner's loaded profile, never the branch's project.yaml.
    (repo / "scripts" / "verify.py").write_text(
        "from pathlib import Path\nPath('evidence.txt').write_text('from-owner\\n')\n",
        encoding="utf-8",
    )
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    res = run_verify(loaded, repo, run_command, reports_dir=reports_dir, run_id="ac1", attempt_no=1)
    assert res is not None and res.passed
    assert Path(res.evidence[0]["stored_path"]).read_text(encoding="utf-8").strip() == "from-owner"


def test_ac_2():
    """AC-2: implementer prompt carries the evidence rule and its pin matches."""
    text = (PROMPTS_DIR / "implementer.md").read_text(encoding="utf-8")
    low = " ".join(text.lower().split())
    assert "real check" in low and "exercises the change" in low
    assert "syntax-only" in low
    assert "failed to start" in low
    assert "name the check not run" in low
    assert "quote the command" in low

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    pins = Path(__file__).resolve().with_name("test_f09.py").read_text(encoding="utf-8")
    pin = _PIN_LINE.search(pins)
    assert pin is not None, "tests/test_f09.py no longer pins IMPLEMENTER_FILE"
    assert pin.group(1) == digest


def test_ac_3(tmp_path: Path):
    """AC-3: verify runs after L1, fails on each failure kind, inert in observe, PR Testing."""
    from factory.verify import VERIFY_RULE_ID, run_verify

    # Rule is registered, in RULE_MODULES, and observable (not on the safety floor).
    assert "factory.verify" in gatemodes.RULE_MODULES
    assert any(r.id == VERIFY_RULE_ID for r in gatemodes.rules())
    assert VERIFY_RULE_ID not in gatemodes.NEVER_OBSERVABLE

    repo, _ = init_verify_repo(tmp_path)
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()

    def make_cfg(
        cmd: str,
        hc: str | None = None,
        timeout: int = 10,
        evidence: list[str] | None = None,
    ):
        return {
            "command": cmd,
            "timeout_sec": timeout,
            "health_check": hc if hc is not None else f"{sys.executable} -c 'pass'",
            "evidence": evidence if evidence is not None else ["evidence.txt"],
            "files": ["scripts/verify.py"],
        }

    # A marker OUTSIDE the checkout: the restore removes whatever a scenario
    # leaves inside it, so "the scenario never ran" must be observed here.
    ran_marker = tmp_path / "scenario-ran"
    scenario_cmd = (
        f"{sys.executable} -c \"from pathlib import Path; "
        f"Path({str(ran_marker)!r}).touch(); "
        "Path('evidence.txt').write_text('ran')\""
    )

    # 1. Health check fails (exit 1): FAIL, and the scenario never runs
    p_hc_fail = base_profile(
        repo,
        verify=make_cfg(
            scenario_cmd,
            hc=f"{sys.executable} -c 'import sys; sys.exit(1)'",
        ),
    )
    r = run_verify(p_hc_fail, repo, run_command)
    assert r is not None and not r.passed and "health check failed" in r.reason
    assert not ran_marker.exists()

    # 2. Health check binary missing (does not start): same, scenario never runs
    p_hc_miss = base_profile(
        repo,
        verify=make_cfg(scenario_cmd, hc="nonexistent_verify_bin_xyz"),
    )
    r = run_verify(p_hc_miss, repo, run_command)
    assert r is not None and not r.passed and "health check failed" in r.reason
    assert not ran_marker.exists()

    # 2b. Health check past its timeout: same, scenario never runs
    p_hc_to = base_profile(
        repo,
        verify=make_cfg(
            scenario_cmd,
            hc=f"{sys.executable} -c 'import time; time.sleep(5)'",
            timeout=1,
        ),
    )
    r = run_verify(p_hc_to, repo, run_command)
    assert r is not None and not r.passed and "health check timed out" in r.reason
    assert not ran_marker.exists()

    # 3. Scenario non-zero exit (3), even when it writes the evidence file
    p_nz = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c \"from pathlib import Path; import sys; "
            "Path('evidence.txt').write_text('partial\\n'); print('boom'); sys.exit(3)\""
        ),
    )
    r = run_verify(p_nz, repo, run_command)
    assert r is not None and not r.passed and "boom" in r.reason
    assert r.failure_kind == "command_failed"

    # 4. Timeout
    p_to = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c 'import time; time.sleep(5)'", timeout=1
        ),
    )
    r = run_verify(p_to, repo, run_command)
    assert r is not None and not r.passed and "timed out" in r.reason.lower()

    # 5. Stale evidence left before run -> cleared before health_check -> FAIL
    (repo / "evidence.txt").write_text("stale\n", encoding="utf-8")
    p_stale = base_profile(repo, verify=make_cfg(f"{sys.executable} -c 'pass'"))
    r = run_verify(p_stale, repo, run_command)
    assert r is not None and not r.passed and "missing" in r.reason.lower()

    # 5b. A stale regular file renamed into place (old mtime, no symlink)
    #     -> FAIL: it did not come from this run
    p_old = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c \"import os; os.rename('app.py', 'evidence.txt')\""
        ),
    )
    r = run_verify(p_old, repo, run_command)
    assert r is not None and not r.passed and "stale" in r.reason.lower()

    # 5c. One of two evidence files missing -> FAIL, naming the one missing
    p_two = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c \"from pathlib import Path; Path('a.txt').write_text('a')\"",
            evidence=["a.txt", "b.txt"],
        ),
    )
    r = run_verify(p_two, repo, run_command)
    assert r is not None and not r.passed
    assert "missing" in r.reason and "b.txt" in r.reason and "a.txt" not in r.reason

    # 6. Symlinked evidence pointing outside checkout -> FAIL
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    p_sym = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c \"import os; os.symlink({str(outside)!r}, 'evidence.txt')\""
        ),
    )
    r = run_verify(p_sym, repo, run_command)
    assert r is not None and not r.passed and "symlink" in r.reason.lower()

    # 7. Backgrounded process killed after pass
    bg_cmd = (
        f"{sys.executable} -c \""
        "import subprocess, sys; "
        "from pathlib import Path; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "Path('evidence.txt').write_text(str(p.pid))"
        "\""
    )
    p_bg = base_profile(repo, verify=make_cfg(bg_cmd))
    r = run_verify(p_bg, repo, pgkill_runner, reports_dir=reports_dir, run_id="r1", attempt_no=1)
    assert r is not None and r.passed
    bg_pid = int(Path(r.evidence[0]["stored_path"]).read_text(encoding="utf-8").strip())
    assert _gone(bg_pid), f"backgrounded process {bg_pid} survived verify"

    # 8. Pass stores evidence beside report and renders optional ## Testing section in PR body
    assert r.evidence and len(r.evidence) == 1
    assert Path(r.evidence[0]["stored_path"]).is_file()

    from factory.l1 import L1Report

    task = make_task()
    l1_rep = L1Report(verdict="pass")
    reports = {
        "L0": {"verdict": "pass", "findings": [], "sentinel_results": []},
        "L1": l1_rep.to_dict(),
        "L2": {"verdict": "pass", "findings": []},
    }
    body_without = build_pr_body(
        task, p_bg, branch="feat/t1", base_sha="a" * 40, head_sha="b" * 40,
        changed_paths=["app.py"], reports=reports, l1_report=l1_rep, attempt=1,
    )
    check_pr_body(body_without)
    assert "## Testing" not in body_without

    body_with = build_pr_body(
        task, p_bg, branch="feat/t1", base_sha="a" * 40, head_sha="b" * 40,
        changed_paths=["app.py"], reports=reports, l1_report=l1_rep, attempt=1,
        verify_evidence=r.evidence,
    )
    check_pr_body(body_with)
    assert "## Testing" in body_with
    assert "evidence.txt" in body_with
    # A3: PR body never leaks the owner's absolute host path (stored_path)
    assert str(reports_dir) not in body_with
    assert str(tmp_path) not in body_with

    # 9. A failure FAILs the round in enforce mode: the verify report fails and
    # the finding rides the fix list (the next round's implementer prompt).
    from factory.orchestrator import _fix_findings
    from factory.verify import VERIFY_RULE_ID, run_verify_after_l1

    p_enf = base_profile(
        repo,
        verify=make_cfg(
            f"{sys.executable} -c 'import sys; print(\"enforce-fail\"); sys.exit(2)'"
        ),
        gates={"modes": {"verify_failed": "enforce"}},
    )
    v_rep, ev = run_verify_after_l1(p_enf, repo, pgkill_runner)
    assert v_rep is not None and v_rep["verdict"] == "fail" and ev is None
    assert v_rep["findings"][0]["id"] == VERIFY_RULE_ID
    assert "enforce-fail" in v_rep["findings"][0]["text"]
    fix_list = _fix_findings({**reports, "verify": v_rep}, [], None, False, None)
    assert any(
        f"[verify {VERIFY_RULE_ID}]" in line and "enforce-fail" in line
        for line in fix_list
    ), fix_list


def test_ac_4(tmp_path: Path, monkeypatch):
    """AC-4: factory verify-check records N runs; enforce refuses without all-pass record."""
    from factory.verify import require_verify_check

    repo, _ = init_verify_repo(tmp_path)
    factory_root = tmp_path / "factory_root"
    factory_root.mkdir()

    verify_cfg = {
        "command": f"{sys.executable} scripts/verify.py",
        "timeout_sec": 15,
        "health_check": f"{sys.executable} -c 'pass'",
        "evidence": ["evidence.txt"],
        "files": ["scripts/verify.py"],
    }
    profile = base_profile(
        repo,
        verify=verify_cfg,
        gates={"modes": {"verify_failed": "enforce"}},
    )
    ledger = approve_profile(factory_root, profile)

    # Enforce with no record -> refused, naming factory verify-check.
    with pytest.raises(ApprovalLedgerError, match="verify-check"):
        require_verify_check(profile, ledger)

    # Forged file in project repo is ignored.
    (repo / ".factory" / "verify-check.json").write_text(
        json.dumps({"all_passed": True, "runs": 5, "passed": 5}), encoding="utf-8"
    )
    with pytest.raises(ApprovalLedgerError, match="verify-check"):
        require_verify_check(profile, ledger)

    # Partial pass (4 of 5) -> refused.
    ledger.record_verify_check(verify_cfg, sha="a" * 40, runs=5, passed=4)
    with pytest.raises(ApprovalLedgerError, match="verify-check"):
        require_verify_check(profile, ledger)

    # All-pass for a declaration differing in ANY ONE of the five fields
    # (command, health_check, timeout_sec, evidence, files) -> refused.
    for field, alt in (
        ("command", f"{sys.executable} -c 'pass'"),
        ("health_check", "true"),
        ("timeout_sec", 30),
        ("evidence", ["other.txt"]),
        ("files", ["scripts/other.py"]),
    ):
        altered_cfg = {**verify_cfg, field: alt}
        ledger.record_verify_check(altered_cfg, sha="a" * 40, runs=5, passed=5)
        with pytest.raises(ApprovalLedgerError, match="verify-check"):
            require_verify_check(profile, ledger)

    # The owner's CLI, end to end: a fresh clone of main, the default
    # (sandboxed) runner, N as asked, the result in the ledger.
    import yaml

    from factory.cli import build_parser, main

    profile_path = repo / ".factory" / "project.yaml"
    profile_path.write_text(yaml.safe_dump(profile), encoding="utf-8")
    code = main([
        "verify-check", "demo", "--runs", "3",
        "--profile", str(profile_path), "--factory-root", str(factory_root),
    ])
    assert code == 0
    recorded = [e for e in ledger.entries() if e.get("kind") == "verify_check"]
    assert recorded[-1]["runs"] == 3 and recorded[-1]["passed"] == 3
    assert recorded[-1]["all_passed"] is True
    assert recorded[-1]["sha"] == git(repo, "rev-parse", "main")

    # The default runner is the sandbox: a variable of the orchestrator's own
    # environment never reaches the scenario, so the run passes 2 of 2.
    confined_cfg = {
        "command": (
            f"{sys.executable} -c \"import os, sys; from pathlib import Path; "
            "Path('evidence.txt').write_text('ran'); "
            "sys.exit(1 if 'F128_HOST_ONLY' in os.environ else 0)\""
        ),
        "timeout_sec": 30,
        "health_check": "true",
        "evidence": ["evidence.txt"],
    }
    confined_profile = base_profile(
        repo, verify=confined_cfg, gates={"modes": {"verify_failed": "enforce"}}
    )
    monkeypatch.setenv("F128_HOST_ONLY", "yes")
    profile_path.write_text(yaml.safe_dump(confined_profile), encoding="utf-8")
    code = main([
        "verify-check", "demo", "--runs", "2",
        "--profile", str(profile_path), "--factory-root", str(factory_root),
    ])
    assert code == 0, "the scenario saw the orchestrator's environment"
    recorded = [e for e in ledger.entries() if e.get("kind") == "verify_check"]
    assert recorded[-1]["runs"] == 2 and recorded[-1]["all_passed"] is True

    # Now enforce succeeds!
    require_verify_check(profile, ledger)

    # CLI parser default --runs is 5.
    parsed = build_parser().parse_args(["verify-check", "demo"])
    assert parsed.runs == 5

    # And through run_once itself: enforce mode with no record for the current
    # declaration refuses BEFORE any session starts, naming verify-check.
    from _support.f72 import Env72, Seats
    from _support.f128 import FAILING_VERIFY

    env = Env72(
        tmp_path / "run-once-refuse",
        profile_extra={
            "verify": FAILING_VERIFY,
            "gates": {"modes": {"verify_failed": "enforce"}},
        },
    )
    seats = Seats()
    with pytest.raises(ApprovalLedgerError, match="verify-check"):
        env.run(seats)
    assert seats.calls == []  # refused before any session started


def test_observe_inert_vs_enforce(tmp_path: Path):
    """Observe mode records would_refuse only; enforce mode returns a Finding."""
    from factory.verify import VERIFY_RULE_ID, run_verify_after_l1

    repo, _ = init_verify_repo(tmp_path)
    failing_cfg = {
        "command": f"{sys.executable} -c 'import sys; print(\"fail-msg\"); sys.exit(2)'",
        "timeout_sec": 10,
        "health_check": f"{sys.executable} -c 'pass'",
        "evidence": ["evidence.txt"],
        "files": ["scripts/verify.py"],
    }

    # Observe mode (default when gates.modes omits verify_failed)
    p_obs = base_profile(repo, verify=failing_cfg)
    observed: list[dict] = []
    finding_obs, ev_obs = run_verify_after_l1(
        p_obs, repo, run_command, observe=observed.append
    )
    assert finding_obs is None
    assert ev_obs is None
    assert len(observed) == 1
    assert observed[0]["rule"] == VERIFY_RULE_ID
    assert "fail-msg" in observed[0]["reason"]

    # No verify declared: identical (None, None) return
    p_none = base_profile(repo)
    finding_none, ev_none = run_verify_after_l1(p_none, repo, run_command)
    assert finding_none is None and ev_none is None

    # Enforce mode: returns verify report dict with Finding, no evidence
    p_enf = base_profile(
        repo, verify=failing_cfg, gates={"modes": {VERIFY_RULE_ID: "enforce"}}
    )
    observed_enf: list[dict] = []
    v_rep_enf, ev_enf = run_verify_after_l1(
        p_enf, repo, run_command, observe=observed_enf.append
    )
    assert v_rep_enf is not None
    assert v_rep_enf["layer"] == "verify"
    assert v_rep_enf["verdict"] == "fail"
    assert v_rep_enf["findings"][0]["id"] == VERIFY_RULE_ID
    assert "fail-msg" in v_rep_enf["findings"][0]["text"]
    assert ev_enf is None
    assert observed_enf == []

    # Egress scrub strips secret values from verify failure output
    secret = "sk-ant-" + "q" * 40
    p_sec = base_profile(
        repo,
        verify={
            "command": f"{sys.executable} -c 'import sys; print({secret!r}); sys.exit(1)'",
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
        gates={"modes": {VERIFY_RULE_ID: "enforce"}},
    )
    v_rep_sec, _ = run_verify_after_l1(
        p_sec, repo, run_command, egress_secrets=(secret,)
    )
    assert v_rep_sec is not None
    assert secret not in v_rep_sec["findings"][0]["text"]


def test_checkout_restored_after_verify(tmp_path: Path):
    """A2: file listing and git status are identical before and after verify."""
    from factory.verify import VERIFY_RULE_ID, run_verify_after_l1

    repo, _ = init_verify_repo(tmp_path)
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()

    def tree_state() -> tuple[list[str], str]:
        files = sorted(
            str(p.relative_to(repo))
            for p in repo.rglob("*")
            if ".git" not in p.parts
        )
        status = git(repo, "status", "--porcelain")
        return files, status

    before = tree_state()

    # 1. Pass that creates evidence + stray file + modifies a tracked file
    pass_cmd = (
        f"{sys.executable} -c \""
        "from pathlib import Path; "
        "Path('evidence.txt').write_text('ok\\n'); "
        "Path('stray.pid').write_text('1234\\n'); "
        "Path('app.py').write_text('# dirty\\n')"
        "\""
    )
    p_pass = base_profile(
        repo,
        verify={
            "command": pass_cmd,
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    )
    v_rep, ev = run_verify_after_l1(
        p_pass, repo, run_command, reports_dir=reports_dir, run_id="r2", attempt_no=1
    )
    assert v_rep is None and ev and Path(ev[0]["stored_path"]).is_file()
    assert tree_state() == before

    # 2. Observe-mode fail that leaves stray files + modifies tracked file
    fail_cmd = (
        f"{sys.executable} -c \""
        "import sys; from pathlib import Path; "
        "Path('stray_fail.tmp').write_text('x\\n'); "
        "Path('app.py').write_text('# dirty-fail\\n'); "
        "sys.exit(2)"
        "\""
    )
    p_obs = base_profile(
        repo,
        verify={
            "command": fail_cmd,
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    )
    obs: list[dict] = []
    v_rep_obs, ev_obs = run_verify_after_l1(
        p_obs, repo, run_command, observe=obs.append
    )
    assert v_rep_obs is None and ev_obs is None and len(obs) == 1
    assert tree_state() == before

    # 3. Enforce-mode fail that leaves stray files + modifies tracked file
    p_enf = base_profile(
        repo,
        verify={
            "command": fail_cmd,
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
        gates={"modes": {VERIFY_RULE_ID: "enforce"}},
    )
    v_rep_enf, ev_enf = run_verify_after_l1(p_enf, repo, run_command)
    assert v_rep_enf is not None and v_rep_enf["verdict"] == "fail" and ev_enf is None
    assert tree_state() == before


def _gone(pid: int) -> bool:
    """True once ``pid`` no longer exists. A bounded wait: a killed child
    stays a zombie until the system reaps it, and a zombie still answers
    ``kill(pid, 0)`` — which would read as "survived" under load."""
    for _ in range(60):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)  # never leave a fixture process behind
    return False


def _tagged_pids(token: str) -> "list[int]":
    """Host pids whose command line carries ``token``."""
    out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True,
                         text=True, check=True).stdout
    return [int(line.split(None, 1)[0]) for line in out.splitlines()
            if token in line]


def _token_gone(token: str) -> bool:
    """True once no host process carries ``token`` on its command line.

    A sandboxed child's own pid cannot be checked from the host: on Linux
    the sandbox runs in its own pid namespace, so the number it reports
    names some other host process (CI hit EPERM on one). The token in the
    child's argv is visible host-side on both platforms. Bounded wait for
    the same zombie reason as ``_gone``."""
    for _ in range(60):
        if not _tagged_pids(token):
            return True
        time.sleep(0.05)
    for pid in _tagged_pids(token):  # never leave a fixture process behind
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return False


def test_sandbox_kills_backgrounded_process(tmp_path: Path):
    """B2: through the real sandboxed_runner a backgrounded process is
    killed after a pass and on a timeout."""
    from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner
    from factory.runs import cleanup_run, create_run
    from factory.verify import run_verify

    repo, _ = init_verify_repo(tmp_path)
    factory_root = tmp_path / "factory_root"
    factory_root.mkdir()
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    token = f"f128-bg-{uuid.uuid4().hex}"
    sleeper = (f"subprocess.Popen([{sys.executable!r}, '-c', "
               f"'import time; time.sleep(60)', {token!r}])")

    # After a pass: the scenario starts a server-like child, records its
    # pid as evidence and exits 0.
    bg_cmd = (
        f"{sys.executable} -c \"import subprocess, sys; from pathlib import Path; "
        f"p = {sleeper}; Path('evidence.txt').write_text(str(p.pid))\""
    )
    # On a timeout: same child, then the scenario hangs past its timeout.
    # The pid goes to the sandbox's HOME, which the checkout restore keeps
    # (the checkout's own files are put back, so a pid file there is gone).
    hang_cmd = (
        f"{sys.executable} -c \"import subprocess, sys, time; from pathlib import Path; "
        f"p = {sleeper}; Path.home().joinpath('bg.pid').write_text(str(p.pid)); "
        "time.sleep(30)\""
    )

    def profile_for(command: str, timeout: int) -> dict:
        return base_profile(
            repo,
            verify={
                "command": command,
                "timeout_sec": timeout,
                "health_check": "true",
                "evidence": ["evidence.txt"],
            },
        )

    clean = create_run(
        base_profile(repo)["name"], repo, factory_root=factory_root, ref="main"
    )
    try:
        passing = profile_for(bg_cmd, 15)
        gate_settings(passing, clean, factory_root)
        runner = sandboxed_runner(clean.root, clean.settings_path, profile=passing)
        res = run_verify(
            passing, clean.root, runner,
            reports_dir=reports_dir, run_id="sbx-bg", attempt_no=1,
        )
        assert res is not None and res.passed, res
        stored = Path(res.evidence[0]["stored_path"])
        assert stored.read_text(encoding="utf-8").strip()
        assert _token_gone(token), f"{token} survived a passing sandboxed verify"

        hanging = profile_for(hang_cmd, 3)
        res = run_verify(hanging, clean.root, runner)
        assert res is not None and not res.passed, res
        assert res.failure_kind == "timeout"
        assert (clean.root / ".home" / "bg.pid").read_text(encoding="utf-8").strip()
        assert _token_gone(token), f"{token} survived a sandboxed verify timeout"
    finally:
        cleanup_run(clean)


def test_orchestrator_sites(tmp_path: Path, monkeypatch):
    """B1/B4: _open_run_ledger enforces AC-4; _layer_l1 uses st.runner & reports['verify']."""
    from types import SimpleNamespace

    from factory import orchestrator
    from factory.l1 import L1Report
    from factory.verify import VERIFY_RULE_ID

    repo, sha = init_verify_repo(tmp_path)
    factory_root = tmp_path / "factory_root"
    factory_root.mkdir()
    verify_cfg = {
        "command": f"{sys.executable} -c 'import sys; print(\"vfail\"); sys.exit(2)'",
        "timeout_sec": 10,
        "health_check": f"{sys.executable} -c 'pass'",
        "evidence": ["evidence.txt"],
    }
    profile = base_profile(
        repo,
        verify=verify_cfg,
        gates={"modes": {VERIFY_RULE_ID: "enforce"}},
    )
    approve_profile(factory_root, profile)

    # _open_run_ledger refuses enforce without an all-pass verify-check record
    with pytest.raises(ApprovalLedgerError, match="verify-check"):
        orchestrator._open_run_ledger(factory_root, profile)

    # _layer_l1 invokes verify with st.runner and records failure under reports["verify"]
    seen_runners: list[object] = []
    sentinel_runner = object()

    def spy_run_verify_after_l1(prof, r, runner, **kw):
        seen_runners.append(runner)
        return (
            {
                "layer": "verify",
                "verdict": "fail",
                "findings": [
                    {"id": VERIFY_RULE_ID, "text": "vfail", "file": None, "line": None}
                ],
            },
            None,
        )

    monkeypatch.setattr(orchestrator, "run_l1", lambda *a, **kw: L1Report(verdict="pass"))
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_l1", lambda *a, **kw: L1Report(verdict="pass"))
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_l1", orchestrator.run_l1)

    monkeypatch.setattr(orchestrator, "_keep_wip", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "run_verify_after_l1", spy_run_verify_after_l1)

    class _DummyTrace:
        def phase(self, _name):
            import contextlib

            return contextlib.nullcontext()

        def gate_checks(self, _rep):
            pass

    st = SimpleNamespace(
        l0=SimpleNamespace(verdict="pass"),
        l1=None,
        profile=profile,
        clean=SimpleNamespace(root=repo),
        base_sha=sha,
        head_sha=sha,
        task=make_task(),
        runner=sentinel_runner,
        reports={"L0": {"verdict": "pass"}, "L1": None, "L2": None},
        trace=_DummyTrace(),
        egress_secrets=(),
        observe=lambda _rec: None,
        reports_dir=tmp_path / "reports",
        work=SimpleNamespace(run_id="r-site"),
        attempt_no=1,
        verify_evidence=None,
    )
    ctx = SimpleNamespace(gate_timeout_sec=30)
    orchestrator._layer_l1(ctx, st)  # type: ignore[arg-type]

    assert seen_runners == [sentinel_runner]
    assert st.reports["L1"]["verdict"] == "pass"
    assert st.reports["verify"]["verdict"] == "fail"
    assert st.reports["verify"]["findings"][0]["id"] == VERIFY_RULE_ID


def test_symlinked_parent_dir_refused_and_outside_survives(tmp_path: Path):
    """A1: committed symlinked parent dir is refused at clear time; outside files survive."""
    from factory.verify import run_verify

    repo, _ = init_verify_repo(tmp_path)
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    victim_file = outside / "victim.txt"
    victim_file.write_text("keep-me\n", encoding="utf-8")
    victim_sub = outside / "victimdir"
    victim_sub.mkdir()
    (victim_sub / "nested.txt").write_text("keep-dir\n", encoding="utf-8")

    os.symlink(outside, repo / "build")
    git(repo, "add", "build")
    git(repo, "commit", "-m", "commit symlink dir")

    for ev_path in ("build/victim.txt", "build/victimdir"):
        profile = base_profile(
            repo,
            verify={
                "command": f"{sys.executable} -c 'pass'",
                "timeout_sec": 10,
                "health_check": f"{sys.executable} -c 'pass'",
                "evidence": [ev_path],
            },
        )
        res = run_verify(profile, repo, run_command)
        assert res is not None and not res.passed
        assert ev_path in res.reason and "symlink" in res.reason.lower()

    assert victim_file.is_file() and victim_file.read_text(encoding="utf-8") == "keep-me\n"
    assert (victim_sub / "nested.txt").is_file()


def test_restore_undoes_staged_changes_and_moved_head(tmp_path: Path):
    """A2: staged changes and commits made during verify are completely undone."""
    from factory.verify import run_verify

    repo, _ = init_verify_repo(tmp_path)

    def git_snapshot():
        files = sorted(
            str(p.relative_to(repo)) for p in repo.rglob("*") if ".git" not in p.parts
        )
        return (
            files,
            git(repo, "status", "--porcelain"),
            git(repo, "rev-parse", "HEAD"),
            git(repo, "diff", "--cached"),
        )

    before = git_snapshot()

    # 1. Scenario stages a tracked file modification (git add app.py)
    stage_cmd = (
        f"{sys.executable} -c \"from pathlib import Path; "
        "Path('app.py').write_text('# staged\\n'); "
        "Path('evidence.txt').write_text('ok\\n')\" && git add app.py"
    )
    p_stage = base_profile(
        repo,
        verify={
            "command": stage_cmd,
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    )
    res = run_verify(p_stage, repo, run_command)
    assert res is not None and res.passed
    assert git_snapshot() == before

    # 2. Scenario commits a change (moving HEAD)
    commit_cmd = (
        f"{sys.executable} -c \"from pathlib import Path; "
        "Path('app.py').write_text('# committed\\n'); "
        "Path('evidence.txt').write_text('ok\\n')\" "
        "&& git add app.py && git commit -m 'moved head'"
    )
    p_commit = base_profile(
        repo,
        verify={
            "command": commit_cmd,
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    )
    res2 = run_verify(p_commit, repo, run_command)
    assert res2 is not None and res2.passed
    assert git_snapshot() == before


def test_runner_required_and_evidence_size_cap(tmp_path: Path, monkeypatch):
    """N1: runner=None fails closed; N2: evidence over size cap is refused before copy."""
    from factory import verify as vmod

    repo, _ = init_verify_repo(tmp_path)
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    profile = base_profile(
        repo,
        verify={
            "command": f"{sys.executable} -c \"from pathlib import Path; "
            "Path('evidence.txt').write_bytes(b'x' * 128)\"",
            "timeout_sec": 10,
            "health_check": f"{sys.executable} -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    )

    # N1: runner=None refuses
    with pytest.raises(ValueError, match="runner"):
        vmod.run_verify(profile, repo, runner=None)

    # N2: evidence over cap refuses naming its size, without copying
    monkeypatch.setattr(vmod, "MAX_EVIDENCE_BYTES", 64)
    res = vmod.run_verify(
        profile, repo, run_command, reports_dir=reports_dir, run_id="cap", attempt_no=1
    )
    assert res is not None and not res.passed
    assert "128" in res.reason and "cap" in res.reason.lower()
    assert not list(reports_dir.rglob("evidence.txt"))


def test_sandbox_strips_credentials_and_blocks_egress(tmp_path: Path, monkeypatch):
    """Verify under sandboxed_runner strips credential-shaped env vars and blocks unlisted hosts."""
    from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner
    from factory.runs import cleanup_run, create_run
    from factory.verify import run_verify

    repo, _ = init_verify_repo(tmp_path)
    factory_root = tmp_path / "factory_root"
    factory_root.mkdir()
    secret_val = "sk-ant-" + "z" * 40
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret_val)

    verify_cfg = {
        "command": (
            f"{sys.executable} -c \""
            "import os, urllib.request; "
            "from pathlib import Path; "
            "assert 'ANTHROPIC_API_KEY' not in os.environ, 'secret leaked'; "
            "blocked = False\n"
            "try:\n"
            "    urllib.request.urlopen('https://example.com', timeout=2)\n"
            "except Exception:\n"
            "    blocked = True\n"
            "assert blocked, 'egress not blocked'; "
            "Path('evidence.txt').write_text('sandbox-ok\\n')"
            "\""
        ),
        "timeout_sec": 20,
        "health_check": f"{sys.executable} -c 'pass'",
        "evidence": ["evidence.txt"],
        "files": ["scripts/verify.py"],
    }
    profile = base_profile(repo, verify=verify_cfg)
    clean = create_run(profile["name"], repo, factory_root=factory_root, ref="main")
    try:
        gate_settings(profile, clean, factory_root)
        runner = sandboxed_runner(clean.root, clean.settings_path, profile=profile)
        res = run_verify(profile, clean.root, runner)
        assert res is not None and res.passed, res
    finally:
        cleanup_run(clean)


# An absolute host path (the owner's home, a temp dir, the factory root).
_ABS_PATH = re.compile(r"(?<![\w.])/(?:Users|home|private|var|tmp|mnt|opt)/")


def _review_inputs(run) -> list:
    """What a run's reviewers were handed: each review seat's prompt, in
    the form two runs of the same scripted round can be compared with."""
    from _support import f126

    return [(seat, f126.stable(prompt, run.env.tmp))
            for seat, prompt, *_ in run.seats.calls if seat != "implementer"]


def test_verify_end_to_end_round(tmp_path: Path, monkeypatch):
    """A real scripted round through run_once, four ways (the brief's
    attack 4): no verify; a failing verify in observe; a passing verify;
    a failing verify in enforce."""
    from _support import f126
    from _support.f128 import four_rounds

    from factory.verify import VERIFY_RULE_ID

    rounds = four_rounds(tmp_path, monkeypatch)
    absent, observing, passing, enforcing = (
        rounds[name] for name in ("absent", "observing", "passing", "enforcing"))
    for run in (absent, observing, passing):
        assert run.result.outcome == "pr_opened" and run.pr is not None, run.name

    # (a) vs (b): the same run everywhere a reader looks. Only the
    # would-refuse records differ: one per round, in the stored reports and
    # in the trace, naming the rule, its layer and the scenario's output.
    f126.same_run(absent, observing, rounds=2)
    assert absent.would_refuse() == []
    assert [rec["rule"] for rec in observing.would_refuse()] == [VERIFY_RULE_ID] * 2
    for record in observing.would_refuse():
        assert record["layer"] == "verify"
        assert "verify-e2e-fail" in record["reason"]
    traced = [e for e in observing.trace() if e.get("type") == "would_refuse"]
    assert [event["rule"] for event in traced] == [VERIFY_RULE_ID] * 2
    assert not [e for e in absent.trace() if e.get("type") == "would_refuse"]

    # The checkout the reviewers read is the one the run with no verify
    # hands them, whether the scenario passed (it wrote its evidence files
    # there) or failed after a stray file, a staged edit and a moved HEAD.
    assert len(rounds["absent_checkouts"]) == 2
    assert rounds["observing_checkouts"] == rounds["absent_checkouts"]
    assert rounds["passing_checkouts"] == rounds["absent_checkouts"]
    assert rounds["enforcing_checkouts"] == []  # no review ever started
    assert _review_inputs(observing) == _review_inputs(absent)
    assert _review_inputs(passing) == _review_inputs(absent)

    # (c) a pass adds the Testing section and nothing else: in-repo paths,
    # size and sha256, of evidence stored beside the publishing report.
    testing, rest = f126.split_testing_section(passing.pr.body)
    assert testing is not None
    assert "evidence.txt" in testing and "evidence/out.json" in testing
    assert not _ABS_PATH.search(testing)
    assert str(passing.env.root) not in passing.pr.body
    f126.same_run(absent, passing, rounds=2, other_pr_body=rest)
    attempt = passing.attempts[-1]
    report = Path(attempt["validator_report"])
    stored = report.parent / (report.stem + "-verify")
    text = (stored / "evidence.txt").read_bytes()
    assert text == b"app answered 42" + bytes([10])
    out_json = (stored / "evidence" / "out.json").read_text(encoding="utf-8")
    assert json.loads(out_json) == {"answer": 42}
    assert hashlib.sha256(text).hexdigest()[:12] in testing
    assert passing.would_refuse() == []

    # (d) enforce: every round fails on verify's own report. L1 still reads
    # pass, no reviewer ever runs, the finding rides each next fix prompt,
    # nothing is recorded as would-refuse, and a task that never passes
    # parks on a human with a draft escalation PR — never a publish.
    assert enforcing.result.outcome == "needs_human"
    assert enforcing.result.escalation == "attempts_exhausted"
    assert enforcing.attempts and len(enforcing.reports) == len(enforcing.attempts)
    assert all(a["outcome"] != "pass" for a in enforcing.attempts)
    assert not [s for s in enforcing.seats.seats() if s != "implementer"]
    assert enforcing.pr.draft is True
    assert enforcing.pr.label == "factory-escalation"
    assert enforcing.would_refuse() == []
    for stored_report in enforcing.reports:
        assert stored_report["L1"]["verdict"] == "pass"
        assert stored_report.get("L2") is None
        assert stored_report["verify"]["verdict"] == "fail"
        finding = stored_report["verify"]["findings"]
        assert [f["id"] for f in finding] == [VERIFY_RULE_ID]
        assert "verify-e2e-fail" in finding[0]["text"]
        assert "would_refuse" not in stored_report
    prompts = enforcing.seats.prompts("implementer")[1:]
    assert prompts
    for prompt in prompts:
        assert f"[verify {VERIFY_RULE_ID}]" in prompt
        assert "verify-e2e-fail" in prompt


def test_verify_and_checklist_interaction(tmp_path: Path):
    """F-127 + F-128: a profile with both checklist and verify loads/approves;
    verify fail in enforce skips L2 (no checklist owed/recorded); verify pass
    stores checklist records as before."""
    from _support.f72 import Env72, Seats
    from _support.f127 import CHECK_ITEM, answered, answers, attempt_l2, commit_files
    from _support.f128 import FAILING_VERIFY, PASSING_VERIFY

    from factory.approvals import ApprovalLedger, require_profile_approval

    def make_world(name: str, verify_cfg: dict, *, enforce: bool = False):
        extra: dict = {"checklist": [CHECK_ITEM], "verify": verify_cfg}
        if enforce:
            extra["gates"] = {"modes": {"verify_failed": "enforce"}}
        env = Env72(tmp_path / name, profile_extra=extra)
        commit_files(
            env.repo,
            {"impl.py": "def answer():\n    return 0  # the past miss\n"},
            "fix past miss (#1)",
        )
        # Re-sync bare remote so clones see the checklist source commit.
        git(env.repo, "push", "-q", str(env.remote), "main")
        loaded = load_profile(env.repo / ".factory" / "project.yaml")
        assert loaded["checklist"] and loaded["verify"]
        ledger = ApprovalLedger.for_project(env.root, loaded["name"])
        ledger.record_profile_for(loaded)
        require_profile_approval(loaded, env.root)
        if enforce:
            ledger.record_verify_check(verify_cfg, sha="a" * 40, runs=5, passed=5)
        return env

    # 1. Verify failing in enforce: L2 never runs, so no checklist answer is
    #    owed (the task parks on its attempt budget, not on an unanswered
    #    item) and none is recorded.
    env_fail = make_world("both-fail", FAILING_VERIFY, enforce=True)
    seats_fail = Seats(reviews=(answered(),))
    res_fail = env_fail.run(seats_fail)
    assert res_fail.outcome == "needs_human"
    assert res_fail.escalation == "attempts_exhausted"
    assert not [s for s in seats_fail.seats() if s != "implementer"]
    for attempt in env_fail.task()["attempts"]:
        rep = json.loads(Path(attempt["validator_report"]).read_text(encoding="utf-8"))
        assert rep["verify"]["verdict"] == "fail"
        assert rep.get("L2") is None
        assert "checklist_records" not in json.dumps(rep)

    # 2. Verify passing: L2 runs and the checklist answers are recorded as
    #    before, and the PR carries the Testing section beside them.
    env_pass = make_world("both-pass", PASSING_VERIFY, enforce=True)
    seats_pass = Seats(reviews=(answered(),))
    res_pass = env_pass.run(seats_pass)
    assert res_pass.outcome == "pr_opened"
    l2_rep = attempt_l2(env_pass, 1)
    assert answers(l2_rep) == [("impl-answer", "held")]
    assert "## Testing" in env_pass.prs[0].body

