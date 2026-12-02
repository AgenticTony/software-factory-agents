"""F-68 test support: fixture factory roots with several projects.

The lifecycle dashboard reads a factory root the way the real one does:
the approval ledger under ``approvals/``, import records under
``import/``, stored validator reports under ``reports/``, traces under
``trace/`` and each recorded repo's own ``.factory/`` pair. The builders
here write those stores directly — no model session, no sandbox, no git.

The ledger builder is deliberately hand-rolled (not
:meth:`factory.approvals.ApprovalLedger.append_profile_approval`) because
the hostile-repo tests need recorded ``repo_path`` values the real
writer can never produce: it expands ``~``, resolves symlinks and strips
``..`` before recording, so a symlink, ``~`` or ``..`` path only ever
reaches a ledger by hand. The chain is built exactly the way
:mod:`factory.progress` builds it (numbered lines, SHA-256 of the
previous line, ``json.dumps(sort_keys=True, ensure_ascii=False)``), and
every line passes the approvals schema — the loader cannot tell the
difference, which is the point: the dashboard must not read through what
the writer would never have written.
"""

from __future__ import annotations

import dataclasses
import hashlib
import http.client
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml

from factory.contract import acceptance_hash

# The projects of the multi-project fixture (F-68 AC-1's three, plus one
# that carries every pending-owner-act kind at once).
HEALTHY = "healthy"
STALE = "stale"
ONBOARDING = "onboarding"
BUSY = "busy"
OWN = "home"  # the project of the --queue the dashboard serves

RUN_A = "20261120T090000Z-aaaaaa"
RUN_B = "20261120T100000Z-bbbbbb"
GENESIS = "0" * 64


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def days_ago(days: int) -> str:
    """An ISO stamp this many days before now (inside/outside the week)."""
    return _iso(_now() - timedelta(days=days))


# ------------------------------------------------------------ ledgers --


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


def profile_entry(project: str, repo_path: str | None, *,
                  approved_at: str = "2026-11-01T09:00:00Z",
                  approved_by: str = "owner") -> dict:
    """One schema-valid ``profile`` approval line's payload."""
    entry: dict = {
        "kind": "profile",
        "project": project,
        "groups": {
            "provider": "1" * 64,
            "repo": "2" * 64,
            "paths": "3" * 64,
        },
        "approved_by": approved_by,
        "approved_at": approved_at,
    }
    if repo_path is not None:
        entry["repo_path"] = repo_path
    return entry


def write_ledger(approvals_dir: Path, project: str, entries: list[dict],
                 *, file_name: str | None = None) -> Path:
    """One hand-chained, schema-valid ledger file."""
    prev = GENESIS
    lines = []
    for number, payload in enumerate(entries, start=1):
        record = {"n": number, "prev": prev, **payload}
        text = json.dumps(record, sort_keys=True, ensure_ascii=False)
        prev = _digest(text)
        lines.append(text + "\n")
    path = approvals_dir / f"{file_name or project}.jsonl"
    path.write_text("".join(lines), encoding="utf-8")
    return path


def record_repo(factory_root: Path, project: str, repo_path: str | None) -> Path:
    """Record one project's repo in the factory root's approval ledger."""
    return write_ledger(
        factory_root / "approvals", project,
        [profile_entry(project, repo_path)])


# ------------------------------------------------------------- profiles --


def full_profile(name: str, repo_path: str) -> dict:
    """A profile that loads and validates (the F-31 fixture shape)."""
    return {
        "name": name,
        "repo": {
            "path": repo_path,
            "default_branch": "main",
            "remote": f"https://github.com/fixture/{name}.git",
            "merge_method": "squash",
        },
        "commands": {"setup": "true", "test": "true"},
        "paths": {"risk": {}, "protected": []},
        "dependency_manifests": [],
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }


def make_repo(root: Path, name: str, *, queue: dict | None = None,
              profile: dict | None = None) -> Path:
    """One project repo with a validated profile and (optionally) a queue.

    ``queue=None`` leaves ``tasks.json`` unwritten — the onboarding state.
    """
    repo = root / "repos" / name
    factory_dir = repo / ".factory"
    factory_dir.mkdir(parents=True)
    body = profile or full_profile(name, str(repo))
    (factory_dir / "project.yaml").write_text(
        yaml.safe_dump(body), encoding="utf-8")
    if queue is not None:
        (factory_dir / "tasks.json").write_text(
            json.dumps(queue, indent=2) + "\n", encoding="utf-8")
    return repo


# --------------------------------------------------------------- tasks --


def attempt(
    run_id: str,
    outcome: str = "pass",
    *,
    rounds: int = 1,
    started: str | None = None,
    ended: str | None = None,
    turns: int = 10,
    in_tok: int = 0,
    out_tok: int = 0,
    cost: float | None = None,
    provider: dict | None = None,
    escalation: str | None = None,
    note: str | None = None,
    sentinels: list[dict] | None = None,
    final_review: dict | None = None,
    validator_report: str | None = None,
    ci: bool = False,
) -> dict:
    """One schema-valid attempt record, the F-83 shape."""
    started = started or days_ago(1)
    if ended is None:
        moment = datetime.fromisoformat(started.replace("Z", "+00:00"))
        ended = _iso(moment + timedelta(minutes=60))
    record: dict = {
        "run_id": run_id,
        "slice_id": "",
        "started": started,
        "ended": ended,
        "outcome": outcome,
        "rounds": rounds,
        "turns": turns,
        "prompt_versions": {"implementer": "deadbeef"},
        "skills": [],
    }
    if provider is None and (in_tok or out_tok or cost is not None):
        provider = {"kind": "zai", "model": "glm-5.3"}
    if provider is not None:
        record["provider"] = provider
    if in_tok or out_tok:
        record["input_tokens"] = in_tok
        record["output_tokens"] = out_tok
        record["token_usage"] = {
            "input": in_tok, "cache_read": 0, "cache_write": 0,
            "output": out_tok,
        }
        record["provider_usage"] = [{
            "kind": provider["kind"] if provider else "zai",
            "model": provider["model"] if provider else "glm-5.3",
            "usage": {"input": in_tok, "cache_read": 0,
                      "cache_write": 0, "output": out_tok},
        }]
    if cost is not None:
        record["cost_usd"] = cost
    if escalation:
        record["escalation"] = escalation
    if note is not None:
        record["note"] = note
    if sentinels is not None:
        record["sentinels"] = sentinels
    if final_review is not None:
        record["final_review"] = final_review
    if validator_report is not None:
        record["validator_report"] = validator_report
    if ci:
        record["note"] = " ".join(
            filter(None, [record.get("note"), "CI red on the PR head"]))
    return record


def task(tid: str, status: str, *, title: str | None = None,
         attempts: list[dict] | None = None, **extra) -> dict:
    """One schema-valid task record, the F-31 fixture shape plus extras."""
    text = "text"
    body = {
        "id": tid,
        "title": title if title is not None else f"Task {tid}",
        "source": f"BUILD-ORDER.md#{tid.lower()}",
        "kind": "build",
        "priority": "P1",
        "status": status,
        "depends_on": [],
        "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": [{
            "id": "AC-1",
            "text": text,
            "check": {"type": "test",
                      "ref": "tests/test_feature.py::test_ac_1"},
        }],
        "budget": {"size": "S", "max_attempts": 3, "max_turns": 20,
                   "wall_clock_min": 30},
        "acceptance_hash": acceptance_hash([{
            "id": "AC-1",
            "text": text,
            "check": {"type": "test",
                      "ref": "tests/test_feature.py::test_ac_1"},
        }]),
        "approved_by": "owner",
        "approved_at": "2026-10-01T09:00:00Z",
        "attempts": attempts or [],
    }
    body.update(extra)
    return body


def queue_doc(project: str, tasks: list[dict]) -> dict:
    return {
        "version": 1,
        "project": project,
        "updated_at": "2026-11-20T12:00:00Z",
        "tasks": tasks,
    }


# --------------------------------------------------- import and reports --


def import_record(factory_root: Path, project: str, *, run_id: str,
                  outcome: str, written_at: str | None = None,
                  usage: dict | None = None) -> Path:
    """One F-67 import-session record under ``<root>/import/``."""
    directory = factory_root / "import"
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "import",
        "project": project,
        "run_id": run_id,
        "provider": {"kind": "zai"},
        "model": "glm-5.3",
        "usage": usage or {"input": 100000, "cache_read": 0,
                           "cache_write": 0, "output": 50000},
        "turns": 12,
        "outcome": outcome,
        "proposal_file": f"{project}-{run_id}.refused.json",
        "written_at": written_at or days_ago(1),
    }
    path = directory / f"{project}-{run_id}.record.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def validator_report(factory_root: Path, project: str, run_id: str,
                     attempt_no: int, *, l0: str = "pass", l1: str = "pass",
                     l2: str = "pass",
                     l2_findings: list[dict] | None = None) -> str:
    """One stored validator report (the L0/L1/L2 shape the orchestrator
    writes); returns the path string for the attempt record."""
    directory = factory_root / "reports" / project
    directory.mkdir(parents=True, exist_ok=True)
    report = {
        "L0": {"layer": "L0", "verdict": l0, "findings": [],
               "commands": []},
        "L1": {"layer": "L1", "verdict": l1, "findings": [],
               "commands": [], "red_reasons": {}},
        "L2": {"layer": "L2", "verdict": l2,
               "findings": l2_findings or [], "commands": []},
    }
    path = directory / f"{run_id}-a{attempt_no}.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return str(path)


def write_trace(factory_root: Path, project: str, run_id: str, *,
                task_id: str = "T-1", end: bool = True,
                corrupt_last_line: bool = False):
    """A fixture trace through the real F-30 writer (the F-31 shape)."""
    from factory.trace import TraceWriter

    writer = TraceWriter(factory_root, project, run_id, task_id)
    with writer.phase("implementer") as spend:
        spend.add(SimpleNamespace(
            tokens={"input_tokens": 1200, "output_tokens": 300}))
        writer.session_end(SimpleNamespace(
            status="ok", reason=None,
            tokens={"input_tokens": 1200, "output_tokens": 300},
            total_cost_usd=0.0123, num_turns=3, model="fixture-model",
            duration_ms=41000,
        ), "implementer")
    if corrupt_last_line:
        with writer.path.open("a", encoding="utf-8") as handle:
            handle.write('{"type": "phase_start", "phase": "rev')  # no \n
        return writer.path
    if end:
        writer.run_end("published")
    return writer.path


def append_run_end(factory_root: Path, project: str, run_id: str, *,
                   outcome: str = "published") -> None:
    """Append a run_end line to an open trace (the way the writer would),
    continuing the file's seq numbering."""
    path = factory_root / "trace" / project / f"{run_id}.jsonl"
    last_seq = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            last_seq = max(last_seq, int(json.loads(line).get("seq") or 0))
        except ValueError:
            continue
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "seq": last_seq + 1, "type": "run_end",
            "ts": _iso(_now()), "outcome": outcome,
        }) + "\n")


# ------------------------------------------------------------- fixtures --


@dataclasses.dataclass(frozen=True)
class Fixture:
    """The multi-project factory root and where everything lives."""

    root: Path
    own_queue: Path
    repos: dict  # project name -> repo path
    run_ids: dict  # project name -> a live/finished run id


def fixture_prices(factory_root: Path) -> None:
    """The owner's price table under the factory root — a minimal but
    fully valid model registry (F-100: a ``models`` block always
    carries the whole registry), with the prices the week-cost
    assertions read."""
    factory_root.mkdir(parents=True, exist_ok=True)
    roles = {role: {"kind": "zai", "model": "glm-latest"} for role in (
        "implementer", "reviewer.conformance", "reviewer.hunt",
        "verifier", "importer", "final_review.fix",
        "final_review.strong")}
    (factory_root / "config.yaml").write_text(
        yaml.safe_dump({
            "models": {
                "aliases": {"glm-latest": "glm-5.3"},
                "providers": {"zai": {"origin": "cn"}},
                "stacks": {"standard": {"contained": False,
                                        "roles": roles}},
                "prices": {
                    "zai": {
                        "glm-5.3": {
                            "input": 1.0, "cache_read": 0.0,
                            "cache_write": 0.0, "output": 2.0,
                        },
                    },
                },
            },
        }), encoding="utf-8")


def multi_project_fixture(tmp_path: Path) -> Fixture:
    """The AC-1 factory root: three ledger projects plus the busy project
    that carries every pending-act kind, plus the --queue's own project.

    Stages: healthy → queue; stale → unreadable (schema-broken queue);
    onboarding → onboarding (no queue yet); busy → import review (a
    refused import record); home (own) → queue.
    """
    root = tmp_path / "factory"
    fixture_prices(root)
    (root / "approvals").mkdir(parents=True)

    healthy_repo = make_repo(
        root, HEALTHY,
        queue=queue_doc(HEALTHY, [
            task("wo-1", "draft"),
            task("wo-2", "ready"),
            task("wo-3", "done", attempts=[
                attempt("20260105T090000Z-000001", "pass",
                        started="2026-01-05T09:00:00Z",
                        ended="2026-01-05T10:00:00Z",
                        in_tok=700000, out_tok=100000, cost=0.8),
                attempt(RUN_A, "pass", started=days_ago(0),
                        in_tok=1_000_000, out_tok=500_000, cost=2.0),
            ]),
        ]))
    record_repo(root, HEALTHY, str(healthy_repo))

    stale_repo = make_repo(root, STALE, queue={
        "version": 1,
        "project": STALE,
        "updated_at": "2026-11-20T12:00:00Z",
        "tasks": [{"id": "S-1", "status": "not-a-status",
                   "title": "Half-written queue"}],
    })
    record_repo(root, STALE, str(stale_repo))

    onboarding_repo = make_repo(root, ONBOARDING)
    record_repo(root, ONBOARDING, str(onboarding_repo))

    busy_repo = make_repo(
        root, BUSY,
        queue=queue_doc(BUSY, [
            task("b-draft", "draft"),
            task("b-esc", "needs_human", attempts=[
                attempt(RUN_B, "escalated", rounds=2,
                        in_tok=1_000_000, out_tok=500_000, cost=2.0,
                        escalation="new_dependency",
                        note="the diff adds a package the contract "
                             "did not declare"),
            ]),
            task("b-pr", "in_review", attempts=[
                attempt("20261119T140000Z-cccccc", "pass",
                        in_tok=200000, out_tok=100000, cost=0.5,
                        validator_report=validator_report(
                            root, BUSY, "20261119T140000Z-cccccc", 1)),
            ],
                links={"pr": "https://github.com/fixture/busy/pull/9"}),
        ]))
    record_repo(root, BUSY, str(busy_repo))
    import_record(root, BUSY, run_id="20261121T080000Z-d1d1d1",
                  outcome="refused")

    own_repo = make_repo(root, OWN, queue=queue_doc(OWN, [
        task("h-1", "draft"),
        task("h-2", "done", attempts=[attempt(RUN_A, "pass", rounds=1)]),
    ]))
    own_queue = own_repo / ".factory" / "tasks.json"

    write_trace(root, HEALTHY, RUN_A, task_id="wo-3")
    write_trace(root, BUSY, RUN_B, task_id="b-esc")
    # the --queue's own project's trace, so the F-31 run routes sweep 200
    write_trace(root, OWN, RUN_A, task_id="h-2")

    return Fixture(
        root=root, own_queue=own_queue,
        repos={HEALTHY: healthy_repo, STALE: stale_repo,
               ONBOARDING: onboarding_repo, BUSY: busy_repo, OWN: own_repo},
        run_ids={HEALTHY: RUN_A, BUSY: RUN_B},
    )


def hostile_repo_fixture(tmp_path: Path) -> tuple[Path, Path, dict, Path]:
    """A factory root whose ledger records repo paths the writer could
    never produce, plus one honest repo and the --queue's own project.
    Returns (root, honest_repo, hostile_paths, own_queue). Nothing under
    any hostile path is read — that is what the cards must say, and the
    open-recorder probe in test_f68 proves by observation."""
    root = tmp_path / "hostile-factory"
    fixture_prices(root)
    (root / "approvals").mkdir(parents=True)
    # the repos live OUTSIDE the factory root, the production layout:
    # a recorded repo is an external checkout, not a directory under
    # ~/factory — so the open-recorder probe's allowed set (root +
    # recorded repos) has real edges
    outside = tmp_path / "repos"
    honest_repo = make_repo(outside, "honest", queue=queue_doc("honest", [
        task("o-1", "ready"),
    ]))
    record_repo(root, "honest", str(honest_repo))
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "id_rsa").write_text("fixture secret material\n",
                                       encoding="utf-8")
    link = root / "repos" / "ssh-link"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(secret_dir, target_is_directory=True)
    hostile = {
        "root": "/",                                   # the filesystem root
        "home": str(Path.home()),                      # the owner's home
        "tilde": "~",                                  # unexpanded
        "dotdot": str(root / "repos" / "honest" / ".." / "honest"),
        "symlink": str(link),                          # a symlink elsewhere
    }
    for name, path in hostile.items():
        record_repo(root, f"hostile-{name}", path)
    # two projects claiming the honest repo, both after it in sort order
    # so 'honest' wins and each claim is refused
    record_repo(root, "hostile-duplicate", str(honest_repo))
    record_repo(root, "zz-duplicate", str(honest_repo))
    own_repo = make_repo(outside, "homebase",
                          queue=queue_doc("homebase", [task("hb-1", "ready")]))
    own_queue = own_repo / ".factory" / "tasks.json"
    hostile["link"] = str(link)
    hostile["secret"] = str(secret_dir)
    # A2 (review round 1): a repo path whose PARENT is a symlink — the
    # ledger writer records a resolved path, so any link component in a
    # recorded repo path is a hand-edited ledger and must be refused.
    parent_target = tmp_path / "elsewhere"
    (parent_target / "sneaky" / ".factory").mkdir(parents=True)
    (parent_target / "sneaky" / ".factory" / "project.yaml").write_text(
        "name: sneaky\nrepo:\n  path: /tmp/s\n", encoding="utf-8")
    (parent_target / "sneaky" / ".factory" / "tasks.json").write_text(
        json.dumps(queue_doc("sneaky", [
            task("PARENTLINKMARK-1", "draft")])) + "\n",
        encoding="utf-8")
    parent_link = tmp_path / "linkdir"
    parent_link.symlink_to(parent_target, target_is_directory=True)
    record_repo(root, "hostile-parentlink", str(parent_link / "sneaky"))
    hostile["parentlink"] = str(parent_link / "sneaky")
    return root, honest_repo, hostile, own_queue


@dataclasses.dataclass(frozen=True)
class LeakyFixture:
    """Round-1 A1: recorded repos that try to make a page open or show
    a file from OUTSIDE themselves."""

    root: Path
    own_queue: Path
    markers: dict  # marker -> the project whose OUTSIDE content it marks


def leaky_fixture(tmp_path: Path) -> LeakyFixture:
    """Four ledger-recorded repos, each with one A1 shape, plus the
    --queue's own project with a broken profile. Everything the repos
    point at lives OUTSIDE the factory root AND outside the recorded
    repos — a marker from it on any page, or an open of it recorded by
    the probe, is the leak.

    * leak-profile — a REAL tasks.json, but ``project.yaml`` is a
      symlink to a file whose content is invalid YAML with a marker in
      the offending line (the round-1 repro: the YAML error's source
      snippet pasted it onto the card);
    * leak-queue — a REAL profile, but ``tasks.json`` is a symlink to a
      VALID queue whose task id is a marker (with the guard gone it
      loads and the marker reaches the needs-you strip);
    * leak-dir — a real repo whose whole ``.factory`` directory is a
      symlink to a complete factory pair outside it;
    * leak-yaml — a REGULAR profile.yaml with invalid YAML whose
      offending line carries a marker (the snippet case without any
      symlink: the parse error must show its class and position, never
      the line itself);
    * home (own) — the --queue's own profile is the same broken YAML:
      the error must render snippet-free on the own project's pages
      too.
    """
    root = tmp_path / "leaky-factory"
    (root / "approvals").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    (outside / "secret.yaml").write_text(
        "name: leak\nSECRETKEYLINE: [unclosed\n", encoding="utf-8")
    (outside / "leak-queue.json").write_text(
        json.dumps(queue_doc("leak-queue", [
            task("LEAKMARK-1", "draft", title="leaked title")])) + "\n",
        encoding="utf-8")
    fake = outside / "fake-factory"
    fake.mkdir()
    (fake / "project.yaml").write_text(
        yaml.safe_dump(full_profile("leak-dir", "/tmp/x")),
        encoding="utf-8")
    (fake / "tasks.json").write_text(
        json.dumps(queue_doc("leak-dir", [
            task("FAKEMARK-1", "draft")])) + "\n", encoding="utf-8")

    markers = {}

    leak_profile = make_repo(root, "leak-profile", queue=queue_doc(
        "leak-profile", [task("ok-1", "ready")]))
    (leak_profile / ".factory" / "project.yaml").unlink()
    (leak_profile / ".factory" / "project.yaml").symlink_to(
        outside / "secret.yaml")
    record_repo(root, "leak-profile", str(leak_profile))
    markers["SECRETKEYLINE"] = "leak-profile"

    leak_queue = make_repo(root, "leak-queue")
    (leak_queue / ".factory" / "tasks.json").symlink_to(
        outside / "leak-queue.json")
    record_repo(root, "leak-queue", str(leak_queue))
    markers["LEAKMARK"] = "leak-queue"

    leak_dir = root / "repos" / "leak-dir"
    leak_dir.mkdir(parents=True)
    (leak_dir / ".factory").symlink_to(fake, target_is_directory=True)
    record_repo(root, "leak-dir", str(leak_dir))
    markers["FAKEMARK"] = "leak-dir"

    # a fully valid repo whose run-lease LOCK is a symlink outside it:
    # the lease probe must refuse the open too (A1a's lock half)
    leak_lock = make_repo(root, "leak-lock", queue=queue_doc("leak-lock", [
        task("ok-3", "ready")]))
    (outside / "secret.lock").write_text("held by a fake run\n",
                                          encoding="utf-8")
    (leak_lock / ".factory" / "tasks.json.run.lock").symlink_to(
        outside / "secret.lock")
    record_repo(root, "leak-lock", str(leak_lock))

    leak_yaml = root / "repos" / "leak-yaml"
    (leak_yaml / ".factory").mkdir(parents=True)
    (leak_yaml / ".factory" / "project.yaml").write_text(
        "name: leak-yaml\nrepo:\n  path: /tmp/y\nYAMLMARK: [unclosed\n",
        encoding="utf-8")
    (leak_yaml / ".factory" / "tasks.json").write_text(
        json.dumps(queue_doc("leak-yaml", [task("ok-2", "ready")])) + "\n",
        encoding="utf-8")
    record_repo(root, "leak-yaml", str(leak_yaml))
    markers["YAMLMARK"] = "leak-yaml"

    own_repo = make_repo(root, "homebase", queue=queue_doc("homebase", [
        task("hb-1", "ready")]))
    own_queue = own_repo / ".factory" / "tasks.json"
    (own_repo / ".factory" / "project.yaml").unlink()
    (own_repo / ".factory" / "project.yaml").write_text(
        "name: homebase\nOWNMARK: [unclosed\n", encoding="utf-8")
    markers["OWNMARK"] = "homebase"
    return LeakyFixture(root=root, own_queue=own_queue, markers=markers)


@dataclasses.dataclass(frozen=True)
class FifoFixture:
    """Round-2 A3: recorded repos whose state files would BLOCK a page
    on open (FIFOs) or are links even within their own repo."""

    root: Path
    own_queue: Path
    refused: tuple  # the projects whose cards must show a refusal
    normal: tuple   # the projects that must render normally, unhung


def fifo_fixture(tmp_path: Path) -> FifoFixture:
    """Four ledger-recorded repos (round 2, A3):

    * fifo-queue — a real profile, a FIFO ``tasks.json``;
    * fifo-profile — a real queue, a FIFO ``project.yaml``;
    * fifo-lock — real queue and profile, a FIFO ``tasks.json.run.lock``
      (renders a NORMAL card — the lease probe skips the lock);
    * link-inside — a profile that is a symlink to another file in the
      SAME repo: the pinned decision is to keep refusing it (the
      adapters and the queue are regular files by construction; one
      rule for every file a recorded repo serves).

    A FIFO open for reading blocks until a writer appears — with the
    ``is_file`` half of ``readable_inside`` gone, each of the first
    three hangs the render forever. The test drives them under a hard
    timeout so that fails instead.
    """
    root = tmp_path / "fifo-factory"
    (root / "approvals").mkdir(parents=True)

    fifo_queue_repo = make_repo(root, "fifo-queue")
    os.mkfifo(fifo_queue_repo / ".factory" / "tasks.json")
    record_repo(root, "fifo-queue", str(fifo_queue_repo))

    fifo_profile_repo = make_repo(
        root, "fifo-profile", queue=queue_doc("fifo-profile", [
            task("ok-1", "ready")]))
    (fifo_profile_repo / ".factory" / "project.yaml").unlink()
    os.mkfifo(fifo_profile_repo / ".factory" / "project.yaml")
    record_repo(root, "fifo-profile", str(fifo_profile_repo))

    fifo_lock_repo = make_repo(root, "fifo-lock", queue=queue_doc(
        "fifo-lock", [task("ok-2", "ready")]))
    os.mkfifo(fifo_lock_repo / ".factory" / "tasks.json.run.lock")
    record_repo(root, "fifo-lock", str(fifo_lock_repo))

    link_inside_repo = make_repo(root, "link-inside", queue=queue_doc(
        "link-inside", [task("ok-3", "ready")]))
    factory_dir = link_inside_repo / ".factory"
    (factory_dir / "project.yaml").rename(
        factory_dir / "profile-real.yaml")
    (factory_dir / "project.yaml").symlink_to(
        factory_dir / "profile-real.yaml")
    record_repo(root, "link-inside", str(link_inside_repo))

    own_repo = make_repo(root, "homebase", queue=queue_doc("homebase", [
        task("hb-1", "ready")]))
    own_queue = own_repo / ".factory" / "tasks.json"
    return FifoFixture(
        root=root, own_queue=own_queue,
        refused=("fifo-queue", "fifo-profile", "link-inside"),
        normal=("fifo-lock",))


# ------------------------------------------------- the doctor golden pin --

# The byte-identical proof's fixture: the same layout the pristine
# (pre-F-68) `factory doctor` run was captured against, on 2026-12-02 at
# 0e4b3ae. DOCTOR_GOLDEN below is that exact output with the fixture
# path normalised to <ROOT>. If the extraction into the shared ledger
# read changes ANY byte — finding order, wording, repo order — this pin
# fails. Regenerate only after re-capturing pristine output on purpose.

DOCTOR_FIXTURE_PROJECTS = ("broken", "dup", "dup2", "healthy", "link",
                           "moved", "older", "onboarding")


def doctor_fixture(tmp_path: Path) -> Path:
    """The doctor byte-compare fixture (see DOCTOR_GOLDEN)."""
    root = tmp_path / "doctor-fixture"
    approvals = root / "approvals"
    approvals.mkdir(parents=True)
    repos = root / "repos"

    healthy = repos / "healthy"
    (healthy / ".factory").mkdir(parents=True)
    (healthy / ".factory" / "project.yaml").write_text(
        "name: healthy\nrepo:\n  path: /tmp/x\n", encoding="utf-8")
    (healthy / ".factory" / "tasks.json").write_text(json.dumps({
        "version": 1, "project": "healthy",
        "updated_at": "2026-11-01T10:00:00Z", "tasks": [],
    }, indent=2) + "\n", encoding="utf-8")
    write_ledger(approvals, "healthy",
                 [profile_entry("healthy", str(healthy))])

    onboarding = repos / "onboarding"
    (onboarding / ".factory").mkdir(parents=True)
    (onboarding / ".factory" / "project.yaml").write_text(
        "name: onboarding\nrepo:\n  path: /tmp/y\n", encoding="utf-8")
    write_ledger(approvals, "onboarding",
                 [profile_entry("onboarding", str(onboarding))])

    write_ledger(approvals, "moved",
                 [profile_entry("moved", str(repos / "gone"))])
    write_ledger(approvals, "older", [profile_entry("older", None)])

    duprepo = repos / "duprepo"
    (duprepo / ".factory").mkdir(parents=True)
    (duprepo / ".factory" / "project.yaml").write_text(
        "name: dup\nrepo:\n  path: /tmp/z\n", encoding="utf-8")
    write_ledger(approvals, "dup", [profile_entry("dup", str(duprepo))])
    write_ledger(approvals, "dup2", [profile_entry("dup2", str(duprepo))])

    (approvals / "broken.jsonl").write_text(
        '{"n": 1, "prev": "' + GENESIS + '", "kind": "profile"\n',
        encoding="utf-8")

    write_ledger(approvals, "link",
                 [profile_entry("link", str(repos / "link"))])
    (repos / "link").symlink_to(healthy, target_is_directory=True)
    return root


def normalize_doctor_text(text: str, root: Path) -> str:
    """Fixture paths in doctor output → ``<ROOT>`` (both spellings the
    resolved paths can take, e.g. ``/tmp`` → ``/private/tmp``)."""
    for spelling in {str(root), str(root.resolve()), str(root / "")}:
        text = text.replace(spelling.rstrip("/") + "/", "<ROOT>/")
        text = text.replace(spelling.rstrip("/"), "<ROOT>")
    return text


DOCTOR_GOLDEN = (Path(__file__).parent / "f68_doctor_golden.txt"
                 ).read_text(encoding="utf-8")
# (the pin lives in a data file so the byte-exact long lines it must
# hold do not fight the linter's line-length rule; it is read-only test
# evidence shipped beside this module, protected with it)



# ------------------------------------------------------- the HTTP harness --


class Server:
    """A real dashboard server on loopback (the F-31 harness shape)."""

    def __init__(self, root: Path, queue: Path, port: int = 0):
        from factory.dashboard import make_server

        self.server = make_server(factory_root=root, queue=queue, port=port)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def request(
        self, path: str, *, method: str = "GET", host: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, headers={} if host is None
                         else {"Host": host})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def get(self, path: str, **kw) -> tuple[int, dict[str, str], bytes]:
        return self.request(path, **kw)

    def open_stream(
        self, path: str,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        conn.request("GET", path)
        return conn, conn.getresponse()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


def read_data(resp: http.client.HTTPResponse) -> str | None:
    """The next SSE ``data:`` payload, or None at end of stream."""
    while True:
        line = resp.readline()
        if not line:
            return None
        if line.startswith(b"data: "):
            return line[len(b"data: "):].rstrip(b"\n").decode()
