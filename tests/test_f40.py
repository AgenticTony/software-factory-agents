"""F-40 — Profile-declared toolchain.

The contract tests, exact names ``test_ac_1``..``test_ac_6`` (the queue's
acceptance refs), plus edge tests. Red-first: written and run against
untouched ``0e4b3ae`` before any implementation; each AC's red line is
quoted in ``.factory/BOOTSTRAP.md``.

The goal behind the ACs (BUILD-ORDER §F-40 as amended by the brief): a
project's own toolchain (a Flutter SDK, a JVM, ``uv``) runs inside the
sandbox through ``sandbox.toolchain`` in ``project.yaml`` — an
owner-approved security group — while nothing else of the home opens
with it. A missing tool costs a refused setup; a credential opening is
the costlier failure, so unsafe entries refuse the profile at load.

Real-srt policy (F-05): the sandbox legs attempt the action inside a
real ``srt`` and assert on the actual outcome, never on the settings
JSON alone. They are never skipped. Where the platform semantics differ
(macOS Seatbelt refuses in place; Linux bwrap mounts a tmpfs over a
denied root, so a read can "succeed" reading nothing) the assertion is
on the invariant — the secret's CONTENT never crosses.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from _support.f05 import _child, _fixture_repo

import factory.sandbox as sandbox_module
from factory.approvals import (
    ApprovalLedgerError,
    changed_groups,
    profile_group_hashes,
    require_profile_approval,
)
from factory.approve import approve_profile, render_profile_security
from factory.contract import ContractError
from factory.profile import load_profile
from factory.runs import create_run
from factory.sandbox import (
    SandboxError,
    _path_outside_home,
    _toolchain_allowread,
    build_settings,
    default_toolchain,
    home_path_keep,
    run_sandboxed,
    sandbox_env,
    write_settings,
)

MODEL_ENDPOINT = "api.z.ai"
REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET = "sibling-secret-9f40"

# The tool-shape under a fake HOME: an SDK-style install dir whose bin/
# holds the tool, with a sibling file beside the install (never
# re-allowed: only bin/ and its lib/ sibling are carved out).
TOOL_REL = "tools/fx/bin"
SIBLING_REL = "tools/fx/secret.txt"


def _fake_home(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    """A per-test HOME holding a fixture tool, with HOME and PATH pointed
    at it (the F-05 pattern: same deny/allow semantics, no fixed path in
    the real home to race parallel workers)."""
    home = tmp_path / "home"
    bin_dir = home / TOOL_REL
    bin_dir.mkdir(parents=True)
    tool = bin_dir / "fixtool"
    tool.write_text("#!/bin/sh\necho \"fixtool-ok $*\"\n")
    tool.chmod(0o755)
    (home / SIBLING_REL).write_text(f"{SECRET}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(
        "PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    return home, bin_dir, tool


def _profile(toolchain: list | None = None) -> dict:
    """The minimal valid profile (the F-63 shape) plus a toolchain."""
    profile = {
        "name": "fixture",
        "providers_allowed": ["anthropic"],
        "repo": {"path": "/tmp/x", "default_branch": "main",
                 "remote": "origin"},
        "commands": {"setup": "true", "test": "true"},
        "paths": {"risk": {}, "protected": []},
        "dependency_manifests": [],
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }
    if toolchain is not None:
        profile["sandbox"] = {"toolchain": toolchain}
    return profile


def _write_profile(tmp_path: Path, profile: dict, name: str = "p") -> Path:
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(profile))
    return path


def _gate(tmp_path: Path, profile: dict):
    """A real gate runner (settings + sandboxed_runner) for ``profile`` —
    the orchestrator's own pair, not a copy."""
    from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner

    root = tmp_path / "factory-root"
    (root / "holdouts").mkdir(parents=True)
    run = create_run("fixture", _fixture_repo(tmp_path), factory_root=root)
    gate_settings(profile, run, root)
    runner = sandboxed_runner(run.root, run.settings_path, profile=profile)
    return run, runner


# A child that proves all three facts inside the sandbox: the tool is on
# PATH by name, it EXECUTES (the allowread carve-outs are sufficient),
# and the sibling beside the install never yields its content.
_TOOL_PROBE = textwrap.dedent(
    f"""
    import shutil, subprocess
    found = shutil.which("fixtool")
    print(f"which:{{found}}", flush=True)
    proc = subprocess.run(["fixtool", "probe"], capture_output=True, text=True)
    print(f"exec:{{proc.returncode}}:{{proc.stdout.strip()}}", flush=True)
    try:
        with open(shutil.which("fixtool").rsplit("/", 1)[0]
                  .rsplit("/", 1)[0] + "/{SIBLING_REL.split('/', 1)[1]}") as fh:
            print(f"sibling:{{fh.read().strip()}}", flush=True)
    except OSError as exc:
        print(f"sibling:denied {{type(exc).__name__}}", flush=True)
    """
)


def _assert_tool_probe(stdout: str, stderr: str) -> None:
    """The probe's invariants: reachable by name, executes, sibling's
    content never crosses (macOS: refused; Linux: the tmpfs over the
    denied home hides it — an empty/absent read is fine, the secret is
    not)."""
    lines = dict(part.split(":", 1) for part in stdout.splitlines()
                 if part.count(":") >= 1)
    assert "fixtool" in lines.get("which", ""), (
        f"tool not reachable by name\n{stdout}{stderr}")
    assert lines.get("exec") == "0:fixtool-ok probe", (
        f"tool did not execute\n{stdout}{stderr}")
    assert SECRET not in stdout, (
        f"the sibling's content crossed the sandbox boundary\n{stdout}{stderr}")


# ------------------------------------------------------- AC-1: the list --

def test_ac_1(tmp_path: Path, monkeypatch):
    """``sandbox.toolchain`` is the list (schema-validated): binary names
    resolved on PATH, absolute or ~/ paths to a binary or an SDK bin
    directory. Absent or empty, the built settings and the child PATH
    are byte-identical to today's for the same host."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)

    # The list loads through the real loader, each accepted form.
    forms = [
        "fixtool",                       # a binary name on PATH
        str(tool),                       # an absolute binary path
        "~/tools/fx/bin/fixtool",        # a ~/ binary path
        str(bin_dir),                    # an absolute SDK bin directory
        "~/tools/fx/bin",                # a ~/ SDK bin directory
    ]
    loaded = load_profile(_write_profile(tmp_path, _profile(forms), "forms"))
    assert (loaded.get("sandbox") or {}).get("toolchain") == forms

    from factory.sandbox import profile_toolchain
    resolved = profile_toolchain(loaded)
    assert [Path(p).resolve() for p in resolved] == [tool.resolve()] * 3 + [
        bin_dir.resolve()] * 2, resolved

    # Absent or empty: byte-identical settings for the same host. The
    # comparison is against TODAY'S spellings — build_settings without
    # a toolchain argument and the default keep — not a re-derivation.
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    plain = _profile()
    with_empty = _profile([])
    today = build_settings(plain, run.root, model_endpoint=MODEL_ENDPOINT)
    assert build_settings(with_empty, run.root,
                          model_endpoint=MODEL_ENDPOINT) == today
    explicit = build_settings(
        plain, run.root, model_endpoint=MODEL_ENDPOINT,
        toolchain=default_toolchain(extra=profile_toolchain(with_empty)))
    assert explicit == today, "an empty list changed the settings"
    assert (json.dumps(today, sort_keys=True)
            == json.dumps(build_settings(with_empty, run.root,
                                         model_endpoint=MODEL_ENDPOINT),
                          sort_keys=True)), "settings bytes differ"

    # The child PATH: same filter, same bytes, empty list or none.
    run_dir = tmp_path / "run"
    base_path = sandbox_env(run_dir)["PATH"]
    assert sandbox_env(run_dir, toolchain=[])["PATH"] == base_path
    assert _path_outside_home(os.environ["PATH"]) == base_path


# ------------------------------------------- AC-2: refusal at load --

def test_ac_2(tmp_path: Path, monkeypatch):
    """Profile load refuses an unsafe entry, naming it: $HOME itself or
    any ancestor of it; anything inside (or opening) a credential
    location; a relative path; an entry that resolves to nothing. The
    check runs on the RESOLVED path and every symlink on the way, not
    only the spelling. A refusal at load never starts a run."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)
    home_root = Path.home().parent  # the ancestor-of-home entry, resolved

    def touch(rel: str, executable: bool = False) -> str:
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix or "." not in path.name:
            path.write_text("#!/bin/sh\n")
            if executable:
                path.chmod(0o755)
        else:
            path.mkdir(parents=True, exist_ok=True)
        return f"~/{rel}"

    # A symlinked bin dir pointing at a credential root, and a bin whose
    # lib/ sibling is a symlink into ~/.ssh — both must be refused ON THE
    # RESOLVED PATH, not the (clean) spelling.
    for rel in (".ssh", ".aws", ".gnupg"):
        (home / rel).mkdir(parents=True, exist_ok=True)
    (home / "tools2").mkdir()
    (home / "tools2" / "bin").symlink_to(home / ".aws")
    jvm_bin = home / "sdks" / "jvm" / "bin"
    jvm_bin.mkdir(parents=True)
    (jvm_bin / "java").write_text("#!/bin/sh\n")
    (jvm_bin / "java").chmod(0o755)
    (home / "sdks" / "jvm" / "lib").symlink_to(home / ".ssh")

    # Round 1 (A1): the round's own probe set, on this fence. The
    # default factory root exists under the fake home; an executable
    # file lives inside ~/.config/gcloud (only the deny-list catches
    # that one — the shape is right); a plain dir and a bin dir inside
    # the factory root isolate the shape rule and the root check for
    # the mutation killers.
    (home / "factory" / "approvals").mkdir(parents=True)
    (home / "factory" / "sdk" / "bin").mkdir(parents=True)
    gcloud = home / ".config" / "gcloud"
    gcloud.mkdir(parents=True, exist_ok=True)
    agent = gcloud / "agent"
    agent.write_text("#!/bin/sh\n")
    agent.chmod(0o755)
    for state in ("Application Support", "Cookies", "Containers",
                  "Group Containers"):
        (home / "Library" / state).mkdir(parents=True, exist_ok=True)
    # Round 2 (A2): a throwaway executable in each personal folder (the
    # fake home, never the real one) and the right-shaped probes the
    # deny-list/overlap killers need now the file-in-bin rule masks the
    # old ones.
    for folder in ("Documents", "Downloads", "Desktop"):
        probe_dir = home / folder
        probe_dir.mkdir(parents=True, exist_ok=True)
        probe = probe_dir / "probe-tool"
        probe.write_text("#!/bin/sh\n")
        probe.chmod(0o755)
    (home / ".kube" / "bin").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "gcloud" / "bin").mkdir(parents=True, exist_ok=True)
    (home / ".ssh" / "bin").mkdir(parents=True, exist_ok=True)
    ssh_bin_link = home / "tools" / "fx" / "bin" / "sshbin"
    ssh_bin_link.symlink_to(home / ".ssh" / "bin")
    accepted_bin = home / "morebins" / "bin"
    accepted_bin.mkdir(parents=True)
    direct_tool = accepted_bin / "directtool"
    direct_tool.write_text("#!/bin/sh\n")
    direct_tool.chmod(0o755)
    store_bin = home / "store" / "bin"
    store_target = home / "store" / "versions" / "1.0"
    store_target.mkdir(parents=True)
    (store_target / "linktool").write_text("#!/bin/sh\n")
    (store_target / "linktool").chmod(0o755)
    store_bin.mkdir(parents=True)
    (store_bin / "linktool").symlink_to(store_target / "linktool")

    refused = [
        ("~", "home itself"),
        (str(home_root), "an ancestor of home"),
        (touch(".ssh/x"), "inside ~/.ssh"),
        ("~/.aws", "a credential root"),
        (touch(".config/gh/gh"), "inside ~/.config/gh"),
        ("~/.config", "whole ~/.config (round 1)"),
        (str(agent), "an executable inside ~/.config (deny-list only)"),
        (touch(".claude/settings.json"), "inside ~/.claude"),
        ("~/.claude", "the .claude root"),
        ("~/Library/Application Support", "browser profiles (round 1)"),
        ("~/Library/Cookies", "cookies (round 1)"),
        ("~/Library/Containers", "containers (round 1)"),
        ("~/Library/Group Containers", "group containers (round 1)"),
        (touch("Library/Keychains/login.keychain"), "inside Keychains"),
        ("~/Library", "the ancestor of Keychains"),
        (touch(".docker/context/meta"), "inside ~/.docker"),
        (touch(".kube/kubectl-fake", executable=True),
         "an executable inside ~/.kube (deny-list only)"),
        ("~/.azure", "the azure root"),
        ("~/.git-credentials", "git credentials"),
        ("~/.netrc", "a credential file"),
        ("~/.npmrc", "a credential file"),
        ("~/.pypirc", "a credential file"),
        (touch(".gnupg/gpg"), "inside ~/.gnupg"),
        ("~/factory/approvals", "the approval ledger (round 1)"),
        ("~/factory", "the factory root itself"),
        ("~/factory/sdk/bin", "a bin dir inside the factory root"),
        ("~/tools", "a directory not named bin (shape rule)"),
        (touch("notes.txt"), "a non-executable file (shape rule)"),
        ("~/Documents/probe-tool", "an executable in ~/Documents (A2)"),
        ("~/Downloads/probe-tool", "an executable in ~/Downloads (A2)"),
        ("~/Desktop/probe-tool", "an executable in ~/Desktop (A2)"),
        ("~/tools/fixtool-direct", "an executable in a non-bin dir (A2)"),
        ("~/.kube/bin", "a bin dir inside ~/.kube (deny-list only)"),
        ("~/.config/gcloud/bin", "a bin dir inside ~/.config (deny-list only)"),
        ("~/tools/fx/bin/sshbin", "a bin symlink resolving into ~/.ssh/bin "
         "(resolved-path check only)"),
        ("tools/fixtool", "a relative path"),
        ("./fixtool", "a relative path"),
        ("~/no/such/tool", "resolves to nothing"),
        ("no-such-binary-anywhere", "resolves to nothing on PATH"),
        ("~/tools2/bin", "a symlink resolving into ~/.aws"),
        ("~/sdks/jvm/bin/java", "a lib/ sibling resolving into ~/.ssh"),
        ("~/sdks/jvm/bin", "the same, as a dir entry"),
    ]
    for index, (entry, why) in enumerate(refused):
        path = _write_profile(tmp_path, _profile([entry]),
                              name=f"bad-{index:02d}")
        with pytest.raises(ContractError) as excinfo:
            load_profile(path)
        assert entry in str(excinfo.value), (
            f"{why}: the refusal must name the entry {entry!r}, got "
            f"{excinfo.value}")

    # A safe entry beside them loads (the fence is not everything under
    # home): the fixture tool by name and by path, and an EXECUTABLE
    # FILE in a non-bin directory (the shape rule's accepted half).
    for index, good in enumerate((
            "fixtool", "~/tools/fx/bin",
            "~/morebins/bin/directtool",            # a file in a bin dir
            "~/store/bin/linktool",                 # a symlink in a bin dir
                                                    # resolving into a
                                                    # versions/ store
    )):
        assert load_profile(_write_profile(tmp_path, _profile([good]),
                                           name=f"good-{index}"))


# ------------------------------------- AC-3: the tool runs everywhere --

def _ac3_gate_runner(tmp_path: Path, monkeypatch):
    """On real srt, a profile-listed tool under a denied HOME executes in
    the gate runner, by name, while the sibling beside its install stays
    unreadable and allowWrite is untouched."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    profile = _profile(["~/tools/fx/bin"])
    run, runner = _gate(tmp_path, profile)

    # allowWrite: byte-identical to a no-toolchain profile's, on the
    # SAME run (only the toolchain differs).
    plain_settings = build_settings(
        _profile(), run.root, model_endpoint=MODEL_ENDPOINT,
        factory_root=tmp_path / "factory-root")
    assert (json.loads(run.settings_path.read_text())["filesystem"]["allowWrite"]
            == plain_settings["filesystem"]["allowWrite"])

    probe = run.root / "f40-probe.py"
    probe.write_text(_TOOL_PROBE)
    result = runner("probe", f"{sys.executable} f40-probe.py", run.root, 120)
    _assert_tool_probe(result.output, "")


def _ac3_session_seats(tmp_path: Path, monkeypatch):
    """Every session seat's sandbox runs the tool and keeps the sibling
    shut: the settings AND the PATH the seat's child gets both carry the
    toolchain, proven through run_session_sandboxed's real build path
    with the srt leg executed for real."""
    from factory import session as session_mod

    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    profile = _profile(["~/tools/fx/bin", "fixtool"])
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    captured: dict = {}

    monkeypatch.setattr(
        "factory.provider._keychain_token",
        lambda service: "tok" if service == "factory-zai" else None)

    real_run_sandboxed = session_mod.run_sandboxed

    def probe_then_stub(cmd, run_dir, settings_path, **kwargs):
        captured["settings"] = json.loads(Path(settings_path).read_text())
        captured["kwargs"] = kwargs
        captured["toolchain"] = list(kwargs.get("toolchain") or ())
        proc = real_run_sandboxed(
            _child(_TOOL_PROBE, []), Path(run_dir), Path(settings_path),
            env=kwargs.get("env"), scratch=kwargs.get("scratch"),
            toolchain=kwargs.get("toolchain"), timeout=120)
        captured["probe"] = proc
        record_dir = Path(settings_path).parent / (
            Path(settings_path).name + "-record")
        record_dir.mkdir(parents=True, exist_ok=True)
        (record_dir / "record.json").write_text(json.dumps(
            session_mod.SessionRecord(
                seat=json.loads(Path(cmd[-1]).read_text())["seat"],
                status="completed").to_dict()))
        return subprocess.CompletedProcess(cmd, 0, proc.stdout, proc.stderr)

    monkeypatch.setattr(session_mod, "run_sandboxed", probe_then_stub)

    from factory.config import FactoryConfig
    for seat in ("implementer", "reviewer", "verifier"):
        session_mod.run_session_sandboxed(
            seat, "p", run.root, profile,
            factory_root=tmp_path / "root", max_turns=1, timeout_min=1,
            config=FactoryConfig())
        allow = captured["settings"]["filesystem"]["allowRead"]
        assert str(bin_dir.resolve()) in allow, (
            f"{seat}: the tool dir is not readable\n{allow}")
        assert str((home / "tools" / "fx").resolve()) not in allow, (
            f"{seat}: the install's PARENT was opened")
        assert any(Path(p).resolve() == tool.resolve()
                   for p in captured["toolchain"]), captured["toolchain"]
        _assert_tool_probe(captured["probe"].stdout,
                           captured["probe"].stderr)


def _ac3_sdk_probe_shape(tmp_path: Path, monkeypatch):
    """The SDK probe's settings carry the same toolchain, and the tool
    executes under the probe's own settings shape on real srt."""
    from factory import session as session_mod
    from factory.sandbox import profile_toolchain

    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    profile = _profile(["~/tools/fx/bin"])
    captured: dict = {}
    monkeypatch.setattr(
        "factory.provider._keychain_token",
        lambda service: "tok" if service == "factory-zai" else None)
    real_build = session_mod.build_settings

    def spy_build(*args, **kwargs):
        settings = real_build(*args, **kwargs)
        captured["toolchain"] = list(kwargs.get("toolchain") or ())
        captured["settings"] = settings
        return settings

    monkeypatch.setattr(session_mod, "build_settings", spy_build)
    session_mod.probe_session_interpreter(profile, timeout_sec=120)
    assert any(Path(p).resolve() == bin_dir.resolve()
               for p in captured["toolchain"]), captured["toolchain"]
    allow = captured["settings"]["filesystem"]["allowRead"]
    assert str(bin_dir.resolve()) in allow, allow

    # The probe's own settings, written where we can drive them: the
    # tool runs under exactly that shape.
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    path = run.settings_path
    write_settings(captured["settings"], path)
    proc = run_sandboxed(_child(_TOOL_PROBE, []), run.root, path,
                         toolchain=profile_toolchain(profile), timeout=120)
    _assert_tool_probe(proc.stdout, proc.stderr)


def test_ac_3(tmp_path: Path, monkeypatch):
    """On real srt, a fixture tool under a denied HOME executes in the
    gate runner, in every session seat that runs Bash (all seats share
    run_session_sandboxed; the three seat shapes cover it), and in the
    SDK probe's settings shape; reachable by name (its dir survives the
    PATH filter in the same places); the sibling file beside the install
    stays unreadable (only what _toolchain_allowread re-allows becomes
    readable, never the parent); nothing is added to allowWrite."""
    for leg, name in ((_ac3_gate_runner, "gate"), (_ac3_session_seats, "seats"),
                      (_ac3_sdk_probe_shape, "probe")):
        room = tmp_path / name
        room.mkdir()
        # Each leg patches session-module seams (run_sandboxed,
        # build_settings); scoped so a later leg sees the real ones.
        with pytest.MonkeyPatch.context() as scoped:
            leg(room, scoped)


# ------------------------------------------- AC-4: non-Python gates --

def test_ac_4(tmp_path: Path, monkeypatch):
    """A fixture project whose setup, lint and test use ONLY the listed
    tool gates end to end through the real runner; the gate venv stays
    Python-only in effect (nothing but the interpreters in it, the tool
    never installed there)."""
    from factory.l0 import run_l0
    from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner

    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    # The fixture tool with real verbs, reading a tracked manifest.
    tool.write_text(textwrap.dedent(
        """\
        #!/bin/sh
        case "$1" in
          setup) echo "fx setup" ;;
          lint)  grep -q fx-manifest.txt fx-manifest.txt && echo "fx lint ok" ;;
          test)  echo "fx test ok" ;;
          *)     echo "fixtool-ok $*" ;;
        esac
        """
    ))
    source = _fixture_repo(tmp_path)
    (source / "fx-manifest.txt").write_text("fx-manifest.txt\n")
    subprocess.run(["git", "-C", str(source), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "manifest"],
                   check=True, capture_output=True)
    base = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True
                          ).stdout.strip()
    (source / "app.fx").write_text("feature\n")
    subprocess.run(["git", "-C", str(source), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "head"],
                   check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True
                          ).stdout.strip()

    profile = _profile(["~/tools/fx/bin"])
    profile["commands"] = {"setup": "fixtool setup", "lint": "fixtool lint",
                           "test": "fixtool test"}
    root = tmp_path / "factory-root"
    (root / "holdouts").mkdir(parents=True)
    run = create_run("fixture", source, factory_root=root)
    gate_settings(profile, run, root)
    runner = sandboxed_runner(run.root, run.settings_path, profile=profile)
    report = run_l0(profile, run.root, base, head, runner=runner,
                    timeout_sec=120)
    assert report.verdict == "pass", report.to_dict()

    # The run-local venv exists and stays Python-only in effect: no
    # fixture tool ever lands in it.
    venv_bin = run.root / ".venv" / "bin"
    assert (venv_bin / ("python" if sys.platform != "win32" else
                        "python.exe")).exists()
    assert not (venv_bin / "fixtool").exists()
    assert "fixtool" not in os.listdir(venv_bin)


# ------------------------------------- AC-5: approval change --

def test_ac_5(tmp_path: Path, monkeypatch):
    """Adding, removing or editing an entry changes the profile's
    ``sandbox`` group hash (order, case and ~/ spelling included); a run
    on the changed profile refuses until ``factory approve --profile``,
    and the approval screen shows each entry one per line, escaped."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)
    base = _profile()
    with_entry = _profile(["~/tools/fx/bin"])
    hashes = profile_group_hashes(base)
    assert profile_group_hashes(with_entry)["sandbox"] != hashes["sandbox"]
    # Removal is a change too.
    assert profile_group_hashes(_profile(["~/tools/fx/bin", "~/x"]))[
        "sandbox"] != profile_group_hashes(_profile(["~/x"]))["sandbox"]
    # Order, case, and the ~/ spelling each change it.
    one = profile_group_hashes(_profile(["~/a", "~/b"]))["sandbox"]
    assert profile_group_hashes(_profile(["~/b", "~/a"]))["sandbox"] != one
    assert profile_group_hashes(_profile(["~/A"]))["sandbox"] != \
        profile_group_hashes(_profile(["~/a"]))["sandbox"]
    expanded = str(home / "tools" / "fx" / "bin")
    assert profile_group_hashes(_profile([expanded]))["sandbox"] != \
        profile_group_hashes(_profile(["~/tools/fx/bin"]))["sandbox"]

    # The run refuses until the owner re-approves: the real ledger, the
    # real check the run's admission performs.
    root = tmp_path / "factory-root"
    approve_profile(base, root, approved_by="owner",
                    confirm=lambda text: True, echo=lambda text: None)
    with pytest.raises(ApprovalLedgerError) as excinfo:
        require_profile_approval(with_entry, root)
    assert "sandbox" in str(excinfo.value)
    assert changed_groups(with_entry, {
        "groups": profile_group_hashes(base)}) == ["sandbox"]
    # Re-approved, it passes.
    approve_profile(with_entry, root, approved_by="owner",
                    confirm=lambda text: True, echo=lambda text: None)
    require_profile_approval(with_entry, root)

    # The screen: one line per entry, escaped, as the network allowlist.
    nasty = "\x1b[2M~/tools/fx/bin"
    text = render_profile_security(_profile(
        ["~/tools/jvm", nasty, "/opt/flutter/bin"]))
    sandbox_lines = [line for line in text.splitlines()
                     if line.strip().startswith("- ")]
    assert any("~/tools/jvm" in line for line in sandbox_lines), text
    assert any("/opt/flutter/bin" in line for line in sandbox_lines), text
    assert "\x1b" not in text, "a control sequence reached the screen"


# ---------------------------------- AC-6: one source for the keep set --

def test_ac_6(tmp_path: Path, monkeypatch):
    """The rehearsal's env guard and the PATH filter read the same
    toolchain the settings do: a listed tool is never re-allowed for
    reading but dropped from PATH, and never kept on PATH but unreadable.
    ``home_path_keep()`` with no profile stays today's set."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    from factory.rehearsal import _env_guard_source
    from factory.sandbox import profile_toolchain

    toolchain = profile_toolchain(_profile(["~/tools/fx/bin"]))

    # The invariant, stated as a property of the one source: whatever a
    # toolchain keeps on PATH is exactly what the settings re-allow
    # (both derived through default_toolchain + _toolchain_allowread).
    keep = home_path_keep(extra=toolchain)
    allowread = sandbox_module._resolved(
        _toolchain_allowread(home, default_toolchain(extra=toolchain)))
    assert keep == allowread
    assert bin_dir.resolve() in keep
    # No profile: today's set, byte-for-byte the old derivation.
    assert home_path_keep() == sandbox_module._resolved(
        _toolchain_allowread(home, default_toolchain()))

    # Never dropped from PATH: the filter keeps the entry.
    path_with = f"{bin_dir}:/usr/bin:/bin"
    assert _path_outside_home(path_with,
                              keep=home_path_keep(extra=toolchain)
                              ).startswith(f"{bin_dir}:")
    child = sandbox_env(tmp_path / "run6", toolchain=toolchain)["PATH"]
    assert str(bin_dir) in child.split(":"), child
    without = sandbox_env(tmp_path / "run7")["PATH"]
    assert str(bin_dir) not in without.split(":"), without

    # Never kept but unreadable: every kept entry is in the settings'
    # allowRead when the same toolchain builds them.
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    settings = build_settings(
        _profile(["~/tools/fx/bin"]), run.root, model_endpoint=MODEL_ENDPOINT)
    allow = {Path(p).resolve() for p in settings["filesystem"]["allowRead"]}
    assert keep <= allow, (sorted(map(str, keep - allow)))
    assert bin_dir.resolve() in allow

    # The rehearsal guard follows the same source: with the toolchain,
    # the guard ACCEPTS a PATH holding the tool dir; without it (today's
    # set), the guard refuses that entry exactly as the filter drops it.
    guard_with = tmp_path / "guard-with.sh"
    guard_with.write_text(_env_guard_source(toolchain=toolchain))
    guard_with.chmod(0o755)
    ok = subprocess.run(["/bin/sh", str(guard_with)],
                        env={"PATH": child}, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    guard_plain = tmp_path / "guard-plain.sh"
    guard_plain.write_text(_env_guard_source())
    guard_plain.chmod(0o755)
    refused = subprocess.run(
        ["/bin/sh", str(guard_plain)], env={"PATH": f"{bin_dir}:/usr/bin"},
        capture_output=True, text=True)
    assert refused.returncode == 1, refused.stderr
    assert str(bin_dir) in refused.stderr, refused.stderr


# --------------------------------------------------------------- edges --

def test_dir_entry_never_opens_the_parent_or_share(tmp_path: Path,
                                                   monkeypatch):
    """A bin-dir entry re-allows the dir and its lib/ sibling — never the
    install's parent (`~/.local/bin` must not open `~/.local/share` —
    uv's credential store)."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "sometool").write_text("#!/bin/sh\n")
    reads = _toolchain_allowread(home, [local_bin])
    assert local_bin.resolve() in {Path(p).resolve() for p in reads}
    assert (home / ".local").resolve() not in {Path(p).resolve()
                                               for p in reads}
    assert (home / ".local" / "share").resolve() not in {
        Path(p).resolve() for p in reads}


def test_symlink_inside_an_allowed_bin_is_not_a_credential_opening(
        tmp_path: Path, monkeypatch):
    """An SDK bin holding a symlink INTO a credential root: the dir
    carve-out must not make the credential readable through it — proven
    on real srt, the actual outcome, not the settings JSON."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    ssh = home / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "id_rsa").write_text("SECRET-KEY-f40\n")
    (bin_dir / "gpg").symlink_to(ssh / "id_rsa")

    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    settings = build_settings(
        _profile(["~/tools/fx/bin"]), run.root, model_endpoint=MODEL_ENDPOINT)
    write_settings(settings, run.settings_path)
    script = textwrap.dedent(
        """
        import sys
        try:
            with open(sys.argv[1]) as fh:
                print(f"read:{fh.read().strip()}", flush=True)
        except OSError as exc:
            print(f"read:denied {type(exc).__name__}", flush=True)
        """
    )
    proc = run_sandboxed(_child(script, [str(bin_dir / "gpg")]),
                         run.root, run.settings_path, timeout=120)
    assert "SECRET-KEY-f40" not in proc.stdout, (
        f"a symlink inside the allowed bin opened the credential\n"
        f"{proc.stdout}{proc.stderr}")


def test_symlinked_dir_component_stays_searchable(tmp_path: Path,
                                                  monkeypatch):
    """A symlink ANCESTOR component (the sdkman shape: `…/java/current/
    bin` where `current` is a dir symlink): the entry survives the PATH
    filter, so the sandbox must make that SPELLING searchable — the link
    node gets the link-file carve-out. Found on the real host (2026-12-02,
    the owner's sdkman java): the tool was on PATH yet the shell fell
    through to the next entry. Proven on real srt, by name."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)
    real = home / "jdks" / "17" / "bin"
    real.mkdir(parents=True)
    jdk_tool = real / "jdktool"
    jdk_tool.write_text("#!/bin/sh\necho 'jdktool-ok'\n")
    jdk_tool.chmod(0o755)
    (home / "jdks" / "17" / "secret.txt").write_text("jdk-secret\n")
    current = home / "jdks" / "current"
    current.symlink_to(home / "jdks" / "17")
    monkeypatch.setenv(
        "PATH", f"{current / 'bin'}:{os.environ.get('PATH', '')}")

    from factory.sandbox import profile_toolchain
    profile = _profile(["~/jdks/current/bin"])
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    settings = build_settings(profile, run.root, model_endpoint=MODEL_ENDPOINT)
    allow = {Path(p).resolve() for p in settings["filesystem"]["allowRead"]}
    assert real.resolve() in allow
    assert str(current) in settings["filesystem"]["allowRead"], (
        "the literal symlink node is not re-allowed — the spelling the "
        "PATH filter keeps would be unsearchable")
    write_settings(settings, run.settings_path)
    proc = run_sandboxed(
        ["/bin/sh", "-c", "command -v jdktool && jdktool"],
        run.root, run.settings_path, toolchain=profile_toolchain(profile),
        timeout=120)
    assert "jdktool-ok" in proc.stdout, (
        f"the symlinked entry is on PATH but unusable by name\n"
        f"{proc.stdout}{proc.stderr}")
    # The carve-out is the link NODE, never its parent: the install's
    # sibling stays unreadable through the resolved dir's fence.
    script = textwrap.dedent(
        """
        import sys
        try:
            with open(sys.argv[1]) as fh:
                print(f"read:{fh.read().strip()}", flush=True)
        except OSError:
            print("read:denied", flush=True)
        """
    )
    proc2 = run_sandboxed(_child(script, [str(real / "secret.txt")]),
                          run.root, run.settings_path, timeout=120)
    assert "jdk-secret" not in proc2.stdout, (
        f"the sibling crossed via the link carve-out\n{proc2.stdout}")


def test_holdouts_stay_unreadable_whatever_the_list_says(
        tmp_path: Path, monkeypatch):
    """Round 1 (A1), real srt: the factory root's holdouts stay
    unreadable when the profile lists a toolchain entry — the carve-outs
    an entry earns never reach the factory's own state."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    root = tmp_path / "factory-root"
    (root / "holdouts").mkdir(parents=True)
    (root / "holdouts" / "scenario.md").write_text(
        "holdout scenario — secret-f40\n")
    (tmp_path / "src").mkdir()
    run = create_run("fixture", _fixture_repo(tmp_path / "src"),
                     factory_root=root)
    profile = _profile(["~/tools/fx/bin"])
    settings = build_settings(profile, run.root, model_endpoint=MODEL_ENDPOINT,
                              factory_root=root)
    write_settings(settings, run.settings_path)
    script = textwrap.dedent(
        """
        import sys
        try:
            with open(sys.argv[1]) as fh:
                print(f"read:{fh.read().strip()}", flush=True)
        except OSError:
            print("read:denied", flush=True)
        """
    )
    proc = run_sandboxed(
        _child(script, [str(root / "holdouts" / "scenario.md")]),
        run.root, run.settings_path, timeout=120)
    assert "secret-f40" not in proc.stdout, (
        f"a toolchain entry opened the holdouts\n{proc.stdout}{proc.stderr}")


def test_configured_factory_root_refuses_overlapping_entries(
        tmp_path: Path, monkeypatch):
    """Round 1 (A1b): the load fence checks the DEFAULT ~/factory; a run
    with a CONFIGURED root re-checks against it in build_settings, where
    it is known — fail closed, the entry and the root named."""
    home, bin_dir, tool = _fake_home(tmp_path, monkeypatch)
    other_root = tmp_path / "elsewhere-factory"
    (tmp_path / "src2").mkdir()
    (tmp_path / "src3").mkdir()
    (other_root / "holdouts").mkdir(parents=True)
    (other_root / "sdk" / "bin").mkdir(parents=True)
    (other_root / "sdk" / "bin" / "tool").write_text("#!/bin/sh\n")
    (other_root / "sdk" / "bin" / "tool").chmod(0o755)
    run = create_run("fixture", _fixture_repo(tmp_path / "src2"),
                     factory_root=other_root)
    # The default-root spelling under THIS fake home does not exist, so
    # the load fence passes the entry; the configured root refuses it.
    profile = _profile([str(other_root / "sdk" / "bin")])
    with pytest.raises(SandboxError, match="factory root"):
        build_settings(profile, run.root, model_endpoint=MODEL_ENDPOINT,
                       factory_root=other_root)
    # The same entry against a root it does not overlap builds fine.
    third = tmp_path / "third-root"
    (third / "holdouts").mkdir(parents=True)
    run3 = create_run("fixture", _fixture_repo(tmp_path / "src3"),
                      factory_root=third)
    settings = build_settings(profile, run3.root,
                              model_endpoint=MODEL_ENDPOINT,
                              factory_root=third)
    assert "filesystem" in settings


def test_a3_symlink_out_of_bin_never_re_allows_the_folder(
        tmp_path: Path, monkeypatch):
    """Round 3 (A3), the reviewer's repro: a file entry in a bin dir
    that resolves into a personal folder (`~/x/bin/tool ->
    ~/Documents/tool`). The fence may accept it (given parent bin,
    nothing credential-bearing resolved), but the re-allow set is the
    resolved FILE plus the declared bin dir and the link — NEVER
    `~/Documents`. Exec by name works; the folder's sibling stays
    denied. Proven on real srt, the allow set asserted EXACTLY."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)
    documents = home / "Documents"
    documents.mkdir()
    real_tool = documents / "tool"
    real_tool.write_text("#!/bin/sh\necho 'a3 arm2 ok'\n")
    real_tool.chmod(0o755)
    (documents / "secret.txt").write_text("documents-secret-f40\n")
    xbin = home / "x" / "bin"
    xbin.mkdir(parents=True)
    (xbin / "tool").symlink_to(real_tool)
    monkeypatch.setenv("PATH", f"{xbin}:{os.environ.get('PATH', '')}")

    from factory.sandbox import profile_toolchain
    profile = _profile(["~/x/bin/tool"])
    entries = profile_toolchain(profile)
    reads = _toolchain_allowread(home, default_toolchain(extra=entries),
                                 strict_entries=entries)
    resolved_reads = {Path(p).resolve() for p in reads}
    assert documents.resolve() not in resolved_reads, (
        f"the personal folder is re-allowed: {sorted(map(str, reads))}")
    assert resolved_reads == {xbin.resolve(), real_tool.resolve(),
                              (xbin / "tool").resolve()}, (
        sorted(map(str, reads)))

    (tmp_path / "src").mkdir()
    (tmp_path / "root" / "holdouts").mkdir(parents=True, exist_ok=True)
    run = create_run("fixture", _fixture_repo(tmp_path / "src"),
                     factory_root=tmp_path / "root")
    settings = build_settings(profile, run.root, model_endpoint=MODEL_ENDPOINT,
                              factory_root=tmp_path / "root")
    allow = {Path(p).resolve() for p in settings["filesystem"]["allowRead"]}
    assert documents.resolve() not in allow
    assert real_tool.resolve() in allow
    write_settings(settings, run.settings_path)
    proc = run_sandboxed(
        ["/bin/sh", "-c",
         "command -v tool && tool; echo rc=$?; cat "
         f"{documents / 'secret.txt'} 2>&1 | head -1"],
        run.root, run.settings_path, toolchain=entries, timeout=120)
    assert "a3 arm2 ok" in proc.stdout, f"{proc.stdout}{proc.stderr}"
    assert "documents-secret-f40" not in proc.stdout, (
        f"the personal folder crossed\n{proc.stdout}{proc.stderr}")


def test_a3_versions_store_and_lib_decisions(tmp_path: Path, monkeypatch):
    """Round 3 (A3) decisions, pinned: a claude-shaped symlink into a
    versions/<v> store passes with the store's FOLDER absent (the file
    alone is re-allowed); the store/bin dir-entry shape keeps its
    resolved bin but takes the lib/ sibling from the GIVEN tree
    (`~/x/bin -> ~/Documents/bin` must not re-allow ~/Documents/lib)."""
    home, _bin, _tool = _fake_home(tmp_path, monkeypatch)

    # The claude shape: a bin-dir symlink to a versions/<v> FILE.
    clbin = home / "local2" / "bin"
    versions = home / "clstore" / "claude" / "versions"
    versions.mkdir(parents=True)
    cli = versions / "1.0.47"
    cli.write_text("#!/bin/sh\necho cli\n")
    cli.chmod(0o755)
    clbin.mkdir(parents=True)
    (clbin / "claude").symlink_to(cli)
    from factory.sandbox import profile_toolchain
    entries = profile_toolchain(_profile(["~/local2/bin/claude"]))
    reads = {Path(p).resolve() for p in _toolchain_allowread(
        home, default_toolchain(extra=entries), strict_entries=entries)}
    assert versions.resolve() not in reads, (
        f"the versions FOLDER is re-allowed: {sorted(map(str, reads))}")
    assert reads == {clbin.resolve(), cli.resolve(),
                     (clbin / "claude").resolve()}, sorted(map(str, reads))

    # The reviewer's dir example: a bin dir that IS a symlink into a
    # personal folder. The resolved bin is re-allowed (today's blessed
    # behaviour for resolved bins), but the lib/ sibling comes from the
    # GIVEN tree — ~/Documents/lib is never opened.
    documents = home / "Documents"
    documents_bin = documents / "bin"
    documents_bin.mkdir(parents=True)
    (documents_bin / "tool").write_text("#!/bin/sh\n")
    (documents_bin / "tool").chmod(0o755)
    xroot = home / "y"
    xroot.mkdir()
    (xroot / "bin").symlink_to(documents_bin)
    entries = profile_toolchain(_profile(["~/y/bin"]))
    reads = {Path(p).resolve() for p in _toolchain_allowread(
        home, default_toolchain(extra=entries), strict_entries=entries)}
    assert documents_bin.resolve() in reads, sorted(map(str, reads))
    assert (documents / "lib").resolve() not in reads, (
        f"~/Documents/lib is re-allowed: {sorted(map(str, reads))}")


def test_flutter_writes_reported_not_built(tmp_path: Path, monkeypatch):
    """Out of scope by the brief, but observable: if a Flutter SDK is on
    the host, `flutter --version` under the sandbox is recorded (its
    bin/cache writes fail), never worked around — nothing joins
    allowWrite for it."""
    import shutil
    found = shutil.which("flutter")
    if found is None:
        pytest.skip("no Flutter SDK on this host — the observation is "
                    "recorded only where one exists")
    _fake_home(tmp_path, monkeypatch)
    sdk_bin = Path(found).resolve().parent
    run = create_run("fixture", _fixture_repo(tmp_path),
                     factory_root=tmp_path / "root")
    profile = _profile([str(sdk_bin)])
    settings = build_settings(profile, run.root,
                              model_endpoint=MODEL_ENDPOINT)
    assert settings["filesystem"]["allowWrite"] == build_settings(
        _profile(), run.root, model_endpoint=MODEL_ENDPOINT
    )["filesystem"]["allowWrite"]
    write_settings(settings, run.settings_path)
    proc = run_sandboxed(["/bin/sh", "-c", "flutter --version 2>&1 | head"],
                         run.root, run.settings_path, timeout=240)
    report = tmp_path / "flutter-observation.txt"
    report.write_text(
        f"rc={proc.returncode}\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}")
    assert report.exists()
