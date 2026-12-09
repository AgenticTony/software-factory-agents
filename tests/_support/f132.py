"""F-132 test support: scripted eval reports that carry per-case usage, a
metered wrap over the F-125 seats, and a three-item bench world whose
scripted implementer behaves by the model it resolved to.

Only the model seats are scripted. Everything they are judged over is
real: git, the case store, the eval's own runner (``run_stored_cases``),
the bench's real replay path and the registry's resolver. Nothing here
can spend.

Shapes
======

* A stored-case run's ``usage`` block is the one :func:`factory.eval.
  usage_summary` writes off a run's session records: the four usage
  counts (``None`` where a session left one unknown), ``tokens``,
  ``cache_hit_rate``, ``cost_usd`` (``None`` where a session reported
  no cost — never a 0) and the session counts.
* ``cases.run`` on an eval report names the run (``id``) and the hash of
  every seat prompt it ran with — its CERTIFIED hash, over the shared
  seat text (``prompt_hashes``).
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import inspect
import json
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from _support import f100
from _support.f63 import ledger_approve
from factory.session import SessionRecord

IMPLEMENTER = "implementer.md"
REVIEWER = "reviewer.md"
VERIFIER = "verifier.md"
GRADER = "grader.md"
SEAT_FILES = (IMPLEMENTER, REVIEWER, VERIFIER, GRADER)

# Stand-in prompt-file hashes for scripted reports (64 hex each).
HASHES = {name: hashlib.sha256(f"f132 {name} v1".encode()).hexdigest()
          for name in SEAT_FILES}


def other_hashes(**replaced: str) -> dict:
    """HASHES with some files re-hashed (a prompt change between two
    reports)."""
    return {**HASHES, **replaced}


# ------------------------------------------------------------ usage blocks --


def usage_block(*, input: int = 100, cache_read: int = 900,
                cache_write: int = 0, output: int = 50,
                cost: float | None = 0.01, sessions: int = 1) -> dict:
    """One stored-case run's usage block, in the shape the eval writes."""
    prompt = input + cache_read + cache_write
    return {
        "sessions": sessions, "unknown_sessions": 0,
        "input": input, "cache_read": cache_read, "cache_write": cache_write,
        "output": output, "tokens": prompt + output,
        "cache_hit_rate": (cache_read / prompt) if prompt else None,
        "cost_usd": cost,
        "cost_known_usd": cost or 0.0,
        "cost_sessions": sessions if cost is not None else 0,
    }


def unknown_usage(*, sessions: int = 1) -> dict:
    """A run where no session reported usage or a cost (a seat that died
    before its result): every measure unknown, never a 0."""
    return {"sessions": sessions, "unknown_sessions": sessions,
            "input": None, "cache_read": None, "cache_write": None,
            "output": None, "tokens": None, "cache_hit_rate": None,
            "cost_usd": None, "cost_known_usd": 0.0, "cost_sessions": 0}


# --------------------------------------------------------------- reports ---

def this_profiles_stack_name() -> str:
    """The ``model_stack`` THIS repository's profile names, read off the
    repository's own ``.factory/project.yaml`` — never typed here. The
    CI check holds every record on this repository's ledger to that
    name (F-132 review round 2), so the scripted reports must carry it."""
    from factory.contract import load_profile

    repo = Path(__file__).resolve().parents[2]
    return load_profile(repo / ".factory" / "project.yaml")["model_stack"]


STACK_NAME = this_profiles_stack_name()

#: The stack the scripted reports ran on, as a real eval records it on
#: each case run (``factory.eval._case_stack``): this repository's own
#: stack NAME, and per role the eval starts the provider and model it
#: resolved to. The check compares the name — CI cannot read an owner's
#: private registry to resolve roles — and the roles are typed here for
#: the reader of a record.
STACK = {
    "name": STACK_NAME,
    "roles": {
        "reviewer.conformance": {"kind": "zai", "model": "glm-5.3"},
        "reviewer.hunt": {"kind": "zai", "model": "glm-5.3"},
        "verifier": {"kind": "zai", "model": "glm-5.3"},
        "grader": {"kind": "anthropic", "model": "claude-opus-5-5"},
    },
}


def escape_run(case_id: str, repeat: int, *, caught: bool = True,
               usage: dict | None = None, split: str = "test",
               stack: dict | None = STACK) -> dict:
    """One stored escape case's run record, in the shape ``run_seed``
    writes for a stored case (F-125) plus F-132's ``usage`` and
    ``stack``."""
    stages = {"raw": caught, "verified": caught, "final": caught}
    return {
        "id": case_id, "kind": "escape", "split": split,
        "title": f"case {case_id}", "layers": {"L2": {"verdict": "pass"}},
        "stages": stages, "graded": [], "disagreements": 0,
        "grading": "graded", "grader_failed": 0, "repeat": repeat,
        "usage": usage if usage is not None else usage_block(),
        "stack": stack,
    }


def eval_report(runs: list[dict], *, run_id: str,
                hashes: dict | None = None,
                controls: "list[dict] | None" = None) -> dict:
    """An eval report's ``cases`` part the way ``factory eval`` writes it
    with a stored case set: the runs and the ``run`` block (F-132)."""
    return {"cases": {
        "escapes": list(runs), "controls": list(controls or []),
        "voided": 0, "disagreements": 0,
        "run": {"id": run_id,
                "prompt_hashes": dict(hashes if hashes is not None
                                      else HASHES),
                "role_overrides": {}},
    }}


def cost_pair(before: "list[float | None]", after: "list[float | None]", *,
              caught_before: "list[bool] | None" = None,
              caught_after: "list[bool] | None" = None,
              cases: int = 2, hashes: dict | None = HASHES,
              after_hashes: "dict | None" = None,
              run_ids: "tuple[str, str]" = ("f132-before", "f132-after")):
    """Two reports over the same ``cases`` TEST cases and one run per
    entry of ``before`` / ``after`` (so the lists' length is the repeat
    count): recall per ``caught_*`` (all caught by default) and dollars
    per case straight off the lists. ``after_hashes`` gives the after
    report its own prompt hashes when a prompt CHANGE is being scripted
    (a cut from one hash to another); by default both ran the same.
    """
    # Each side's list is that side's repeat count: a pair may mix
    # lengths (three repeats before, one after).
    assert before and after

    def side(costs, caught, run_id: str, side_hashes: dict = hashes) -> dict:
        runs = []
        for repeat, cost in enumerate(costs, start=1):
            for index in range(cases):
                is_caught = (caught[repeat - 1] if caught else True)
                runs.append(escape_run(
                    f"esc-{index}", repeat, caught=is_caught,
                    usage=usage_block(cost=cost)))
        return eval_report(runs, run_id=run_id, hashes=side_hashes)

    return (side(before, caught_before, run_ids[0]),
            side(after, caught_after, run_ids[1],
                 side_hashes=after_hashes or hashes))


def source(report: dict, name: str) -> dict:
    """A report's source block for a record: its id (``cases.run.id``)
    and the sha256 of the file it was read from."""
    return {"id": report["cases"]["run"]["id"],
            "sha256": hashlib.sha256(
                json.dumps(report, sort_keys=True).encode()).hexdigest(),
            "path": name}


# ------------------------------------------------------- the metered wrap ---

# What one session of each role costs and reads in the scripted world.
RATES = {
    "reviewer.conformance": (0.10, 1000),
    "reviewer.hunt": (0.10, 1000),
    "verifier": (0.20, 2000),
    "grader": (0.30, 3000),
}


class MeteredSeats:
    """The F-125 scripted seats, every returned record stamped with the
    usage and the cost its role costs (:data:`RATES`): four sessions of
    a role read four times its tokens. ``dead`` names roles whose
    session dies before any result (no usage, no cost — unknown)."""

    def __init__(self, seats, *, dead: "tuple[str, ...]" = ()):
        self.seats = seats
        self.dead = tuple(dead)
        self.calls: list[tuple[str, str | None]] = []
        self._lock = threading.Lock()

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        record = self.seats(seat, prompt, run_dir, profile, **kwargs)
        role = kwargs.get("role") or seat
        with self._lock:
            self.calls.append((seat, role))
        if role in self.dead:
            return dataclasses.replace(
                record, status="failed", reason="the sandbox runner crashed",
                tokens=None, usage=None, total_cost_usd=None, result=None)
        cost, tokens = RATES.get(role, (0.0, 0))
        cache_read = tokens // 2
        return dataclasses.replace(
            record,
            tokens={"input_tokens": tokens - cache_read,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 10},
            usage={"input": tokens - cache_read, "cache_read": cache_read,
                   "cache_write": 0, "output": 10},
            total_cost_usd=cost)

    def of_role(self, role: str) -> list:
        return [call for call in self.calls if call[1] == role]


# ------------------------------------------------------------ the bench ---

PROJECT = "fixture"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        text=True).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class Env132:
    """One fixture project holding THREE merged tasks — three bench
    items. Each task makes ``answer<N>()`` return its number (the base
    returns 0) and carries its own hidden contract test; the three
    branch off one base and land as three squash merges.

    ``allowed`` is the profile's ``providers_allowed`` (the default
    admits anthropic beside the project's own zai kind)."""

    TASKS = ("T-real-1", "T-real-2", "T-real-3")

    def __init__(self, tmp_path: Path, *, allowed: "list[str] | None" = None):
        import yaml

        self.tmp = tmp_path
        self.factory_root = tmp_path / "factory-root"
        self.factory_root.mkdir(parents=True)
        self.repo = tmp_path / "proj"
        self.remote = tmp_path / "remote.git"
        self.repo.mkdir(parents=True)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "fixture@example.com")
        _git(self.repo, "config", "user.name", "Fixture")
        _git(self.repo, "config", "core.autocrlf", "false")
        self.allowed = ["anthropic"] if allowed is None else list(allowed)
        self.profile = {
            "name": PROJECT,
            "providers_allowed": self.allowed,
            "repo": {
                "path": str(self.repo),
                "default_branch": "main",
                "remote": str(self.remote),
                "merge_method": "squash",
            },
            "commands": {
                "setup": "true",
                "test": f"{shlex.quote(sys.executable)} -m pytest -q "
                        "-p no:cacheprovider",
            },
            "paths": {"risk": {}, "protected": [".factory/**"]},
            "dependency_manifests": ["pyproject.toml"],
            "deploy": {"mechanism": "none", "auto_on_merge": False},
            "live_checks": {},
            "docs_allowlist": [],
        }
        factory_dir = self.repo / ".factory"
        factory_dir.mkdir()
        (factory_dir / "project.yaml").write_text(
            yaml.safe_dump(self.profile, sort_keys=False))
        self.queue_path = factory_dir / "tasks.json"

        numbers = range(1, len(self.TASKS) + 1)
        (self.repo / "impl.py").write_text("".join(
            f"def answer{number}() -> int:\n    return 0\n\n\n"
            for number in numbers).rstrip("\n") + "\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_base.py").write_text(
            "def test_base():\n    assert True\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "plan.md").write_text("# The plan\n\n" + "".join(
            f"## T-real-{number}: answer{number}() returns {40 + number}\n\n"
            f"The stored configuration read returns the numeric id "
            f"{40 + number}.\n\n" for number in numbers))
        (self.repo / ".gitignore").write_text(".factory/*.lock\n")
        self.base_sha = _commit(self.repo, "base")

        from factory.contract import acceptance_hash

        self.tasks: list[dict] = []
        for number in numbers:
            task_id = f"T-real-{number}"
            branch = f"factory/{task_id}-20261124T00000{number}Z-abc123"
            _git(self.repo, "checkout", "-q", "-b", branch)
            source = (self.repo / "impl.py").read_text().replace(
                f"def answer{number}() -> int:\n    return 0\n",
                f"def answer{number}() -> int:\n    return {40 + number}\n")
            (self.repo / "impl.py").write_text(source)
            (self.repo / "tests" / f"test_hidden{number}.py").write_text(
                hidden_test(number))
            head = _commit(self.repo, f"{task_id}: the fix")
            _git(self.repo, "checkout", "-q", "main")
            _git(self.repo, "merge", "-q", "--squash", branch)
            _commit(self.repo, f"{task_id}: the fix (#{7 + number})")
            pr = f"https://github.com/fixture/proj/pull/{7 + number}"
            acceptance = [{
                "id": "AC-1",
                "text": f"answer{number}() returns {40 + number}",
                "check": {"type": "test",
                          "ref": f"tests/test_hidden{number}.py::test_ac_1"},
            }]
            self.tasks.append({
                "id": task_id,
                "title": f"Return the numeric configuration id {number}",
                "source": f"docs/plan.md#t-real-{number}",
                "kind": "build", "priority": "P1", "status": "in_review",
                "depends_on": [], "risk": [],
                "gates": {"spec_approval": True, "merge": "human",
                          "deploy": "human"},
                "acceptance": acceptance,
                "acceptance_hash": acceptance_hash(acceptance),
                "approved_at": "2026-11-24T10:00:00Z", "approved_by": "owner",
                "budget": {"size": "S", "max_attempts": 3, "max_turns": 20,
                           "wall_clock_min": 30},
                "scope": {"paths": ["impl.py",
                                    f"tests/test_hidden{number}.py"]},
                "attempts": [],
                "links": {"pr": pr, "branch": branch, "pushed_head": head,
                          "merged": pr},
            })
        subprocess.run(
            ["git", "clone", "--quiet", "--bare", str(self.repo),
             str(self.remote)], check=True)
        _git(self.repo, "remote", "add", "origin", str(self.remote))
        _git(self.repo, "fetch", "--quiet", "origin")
        self.queue_path.write_text(json.dumps(
            {"version": 1, "project": PROJECT, "tasks": self.tasks},
            indent=2) + "\n")
        _commit(self.repo, "queue")
        ledger_approve(self.factory_root, self.queue_path)

    def config_path(self) -> Path:
        return self.factory_root / "config.yaml"

    def write_config(self, *, aliases: "dict[str, str] | None" = None) -> Path:
        """``<root>/config.yaml``: the default registry's stacks plus the
        named aliases (a cheap model to point an alias at)."""
        path = self.config_path()
        text = f100.STACKS_YAML
        extra = "".join(f"    {name}: {model}\n"
                        for name, model in (aliases or {}).items())
        if extra:
            text = text.replace("  aliases:\n", "  aliases:\n" + extra, 1)
        path.write_text(text)
        return path

    def forbid(self, kind: str) -> None:
        """Drop ``kind`` from the profile's ``providers_allowed`` and
        re-record the ledger's profile approval."""
        import yaml

        self.allowed = [k for k in self.allowed if k != kind]
        self.profile["providers_allowed"] = self.allowed
        (self.repo / ".factory" / "project.yaml").write_text(
            yaml.safe_dump(self.profile, sort_keys=False))
        _commit(self.repo, "profile: providers_allowed narrowed")
        ledger_approve(self.factory_root, self.queue_path)


def hidden_test(number: int) -> str:
    value = 40 + number
    return ("from impl import "
            f"answer{number}\n\n\ndef test_ac_1():\n"
            f"    assert answer{number}() == {value}  # F132-HIDDEN-{number}\n")


def own_test(number: int, value: str) -> str:
    return ("from impl import "
            f"answer{number}\n\n\ndef test_ac_1():\n"
            f"    assert answer{number}() == {value}\n")


CHEAP_ALIAS = "glm-cheap"
CHEAP_MODEL = "glm-4.5-air"

# What one scripted session costs, by seat, and by the implementer's
# model (the cheap pass or the stack's own).
CHEAP_COST = 1.0
STACK_COST = 5.0
REVIEW_COST = 0.5


class BenchSeats:
    """The bench's scripted seats, priced.

    The implementer's behaviour follows the model it RESOLVED to (the
    registry's answer for its role under the config the replay carries)
    and the slot it is serving (the task id in its prompt): on the cheap
    model the slots in ``fail_cheap`` get the wrong fix — one that
    passes its own proof and fails the hidden test — and every other
    slot, and every slot on the stack's own model, gets the merged fix.
    """

    def __init__(self, *, fail_cheap: "tuple[str, ...]" = ()):
        self.fail_cheap = tuple(fail_cheap)
        self.lock = threading.Lock()
        self.calls: list[dict] = []

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        from factory.models import resolve_role

        run_dir = Path(run_dir)
        role = kwargs.get("role") or seat
        model = None
        if seat == "implementer":
            model = resolve_role(
                profile, kwargs.get("config"), "implementer").model
        with self.lock:
            self.calls.append({"seat": seat, "role": role, "model": model,
                               "run_dir": str(run_dir)})
        if seat == "implementer":
            match = (re.search(r"(BENCH-\d+)", prompt)
                     or re.search(r"(BENCH-\d+)", run_dir.name))
            assert match, f"no bench slot in the implementer prompt:\n{prompt}"
            number = int(match.group(1).split("-")[1])
            cheap_wrong = (model == CHEAP_MODEL
                           and match.group(1) in self.fail_cheap)
            value = f"'{40 + number}'" if cheap_wrong else str(40 + number)
            source = (run_dir / "impl.py").read_text().replace(
                f"def answer{number}() -> int:\n    return 0\n",
                f"def answer{number}() -> int:\n    return {value}\n")
            run_dir.joinpath("impl.py").write_text(source)
            target = run_dir / "tests" / f"test_hidden{number}.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(own_test(number, value))
            cost = CHEAP_COST if model == CHEAP_MODEL else STACK_COST
        else:
            cost = REVIEW_COST
        return SessionRecord(
            seat=seat, status="completed", num_turns=3,
            model=model or "stub-model",
            tokens={"input_tokens": 100, "output_tokens": 40},
            usage={"input": 100, "cache_read": 0, "cache_write": 0,
                   "output": 40},
            total_cost_usd=cost,
            result=("Implemented." if seat == "implementer"
                    else json.dumps({"verdict": "pass", "findings": []})),
        )

    def of_seat(self, seat: str) -> list[dict]:
        return [call for call in self.calls if call["seat"] == seat]


def bench_cli(argv: list[str]) -> int:
    """``factory bench <argv>`` through the CLI's own dispatch."""
    from factory import cli

    try:
        args = cli.build_parser().parse_args(["bench", *argv])
    except SystemExit as exc:  # argparse's own refusal
        return int(exc.code or 0)
    return cli._run_bench(args)


def eval_cli(argv: list[str]) -> int:
    """``factory eval <argv>`` through the CLI's own dispatch."""
    from factory import cli

    try:
        args = cli.build_parser().parse_args(["eval", *argv])
    except SystemExit as exc:  # argparse's own refusal
        return int(exc.code or 0)
    return cli._run_eval(args)


__all__ = [
    "CHEAP_ALIAS", "CHEAP_COST", "CHEAP_MODEL", "GRADER", "HASHES",
    "STACK_NAME", "certified_hashes_with", "prompt_literals",
    "IMPLEMENTER", "RATES", "REVIEW_COST", "REVIEWER", "SEAT_FILES",
    "STACK", "STACK_COST", "VERIFIER", "BenchSeats", "Env132",
    "MeteredSeats", "bench_cli", "cost_pair", "eval_cli", "eval_report",
    "escape_run", "hidden_test", "other_hashes", "own_test", "source",
    "unknown_usage", "usage_block",
]



# ------------------------------------------- the certified hash (review 2) ---

#: The functions of ``factory/prompts.py`` that assemble a seat's text.
#: ``assembled_seat_prompts`` is not among them: it only hands each seat
#: to these, and its key is no seat's text.
ASSEMBLERS = ("assemble_implementer_prompt", "assemble_reviewer_prompt",
              "reviewer_seat_prompts", "assemble_verifier_prompt",
              "assemble_grader_prompt")


def _literal_sites(tree: ast.Module) -> "list[tuple[str, ast.Constant]]":
    """Every string constant a seat can be handed, as ``(where, node)``:
    in an assembler's body — its docstring, the profile KEYS it reads
    (the argument of a ``.get(...)``, the index of a subscript), what a
    text is compared with and the text of a ``raise`` left out, since
    none of them reaches a seat — and in each module-level
    string constant an assembler ADDS to a prompt (the shared blocks:
    ``SEVERITY_RUBRIC``, ``DEFECT_HUNT_LENS``).
    """
    functions = {node.name: node for node in ast.walk(tree)
                 if isinstance(node, ast.FunctionDef)
                 and node.name in ASSEMBLERS}
    missing = [name for name in ASSEMBLERS if name not in functions]
    assert not missing, (
        f"factory/prompts.py no longer defines {missing}: ASSEMBLERS "
        "names the functions that assemble a seat's text")
    blocks = {
        node.targets[0].id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)}
    sites: "list[tuple[str, ast.Constant]]" = []
    for name, function in functions.items():
        not_text: set[int] = set()
        named: set[str] = set()
        for node in ast.walk(function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(
                        first.value, ast.Constant):
                    not_text.add(id(first.value))          # a docstring
            elif isinstance(node, ast.Raise):
                not_text.update(id(inner) for inner in ast.walk(node))
            elif isinstance(node, ast.Call) and isinstance(
                    node.func, ast.Attribute) and node.func.attr == "get" \
                    and node.args and isinstance(node.args[0], ast.Constant):
                not_text.add(id(node.args[0]))            # a profile key
            elif isinstance(node, ast.Subscript) and isinstance(
                    node.slice, ast.Constant):
                not_text.add(id(node.slice))               # a profile key
            elif isinstance(node, ast.Compare):
                # What a seat's text is COMPARED with (which lens a
                # seat gets) is not the text.
                not_text.update(id(inner) for inner in ast.walk(node))
            elif isinstance(node, ast.BinOp):
                # A shared block is ADDED to a prompt; a file's name
                # (``load_prompt(REVIEWER_FILE)``) only selects one.
                for side in (node.left, node.right):
                    if isinstance(side, ast.Name) and side.id in blocks:
                        named.add(side.id)
        for node in ast.walk(function):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and node.value and id(node) not in not_text:
                sites.append((name, node))
        for block in sorted(named):
            sites += [(block, node) for node in ast.walk(blocks[block])
                      if isinstance(node, ast.Constant)
                      and isinstance(node.value, str) and node.value]
    return sites


def prompt_literals(source: str | None = None) -> "list[tuple[str, str]]":
    """Every string literal the seat-prompt assembly can hand a seat, as
    ``(where, literal)``: :func:`_literal_sites` over ``factory/prompts.py``
    — or over ``source``, a module of the same shape.

    Args:
        source: The module's text; the committed ``factory/prompts.py``
            when not given.

    Returns:
        The sites, first occurrence first, each ``(where, literal)``
        once.
    """
    import factory.prompts

    tree = ast.parse(source if source is not None
                     else inspect.getsource(factory.prompts))
    return list(dict.fromkeys((where, node.value)
                              for where, node in _literal_sites(tree)))


def certified_hashes_with(where: str, literal: str) -> dict:
    """The certified seat prompt hashes (:func:`factory.prompts.
    seat_prompt_hashes`) with ONE string literal of the assembly edited
    in the module's own source — every site of it under ``where`` — the
    way an edit to the assembly would read on the next import. The
    module is parsed, edited and run in a fresh namespace: the committed
    file is never touched.

    Args:
        where: The assembler (or shared block) the literal sits in.
        literal: The literal as it stands.

    Returns:
        ``{file name: sha256 hex}`` for the edited module.

    Raises:
        AssertionError: ``where`` holds no such literal — then nothing
            was edited and the figure would be the unedited one's.
    """
    import factory.prompts

    tree = ast.parse(inspect.getsource(factory.prompts))
    sites = [node for site, node in _literal_sites(tree)
             if site == where and node.value == literal]
    assert sites, f"{where} holds no string literal {literal!r}"
    for node in sites:
        node.value = literal + "\u00abedited\u00bb"
    namespace = {"__name__": "factory.prompts.with-one-literal-edited"}
    exec(compile(ast.unparse(tree), "<prompts, one literal edited>", "exec"),
         namespace)
    return namespace["seat_prompt_hashes"]()
