"""F-122 — A provider's out-of-balance error stops like quota.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f122.py::test_ac_N``
means a test function with exactly that name.

Three criteria (BUILD-ORDER §F-122; AC-4 is the owner's manual step,
recorded in .factory/BOOTSTRAP.md §F-122):

- AC-1 the session record carries the provider's HTTP error status as
  data: ``SessionRecord.api_status`` (the SDK's ``api_error_status``, an
  int or None), set whatever the result subtype is, beside the unchanged
  ``reason``; it survives every exit path of the runner, the record file
  and the trace;
- AC-2 ONE classifier, data first: ``is_quota`` reads the status, falls
  back to today's text match only for records with no status, and every
  consumer routes through it;
- AC-3 end to end, a 402 ends the run as quota (requeue, one aborted
  attempt, no second session), from the implementer, the verifier
  fan-out and the reviewer repair.

Real vs stubbed: git, the clone manager, the queue, the gates, the
stores and the renders are real; the SDK stream is scripted. Every
scripted seat here goes through the REAL record path — ``run_session``
over a scripted ``ResultMessage`` — so the records the orchestrator
classifies are the ones it would see from a provider that answered 402.
No network, no paid call.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from _support.f16 import MOCK_SEED_FINDINGS, ScriptedSeats
from _support.f57 import (
    ScriptedRunner,
    _broken_wo,
    _completed,
    _proposal,
    _prose_repo,
)
from _support.f63 import importer_fixture_approve, ledger_approve
from _support.f72 import IMPL_GOOD, TEST_SOURCE, _finding, _task, _verdict
from _support.f76 import OFF_PEAK_NOW, Env76
from _support.f86 import IMPL_LINTY, RepairSeats, env86
from claude_agent_sdk import ProcessError, ResultError, ResultMessage

import factory.importer as importer
import factory.orchestrator as orch
import factory.pipeline.accounting as accounting
from factory.config import FactoryConfig
from factory.eval import (
    build_soloadventurer_fixture,
    run_seed,
    seed_by_id,
)
from factory.importer import ImportRefused
from factory.mergeorder import Protection
from factory.provider import ZAI_BASE_URL
from factory.session import (
    SessionRecord,
    _read_record_quietly,
    record_field_error,
    run_session,
)
from factory.trace import TraceWriter

REPO = Path(__file__).resolve().parent.parent

# ------------------------------------------------- scripted SDK result shapes --

_USAGE = {"input_tokens": 100, "output_tokens": 20}
_MODEL_USAGE = {"stub-model": {
    "inputTokens": 100, "outputTokens": 20, "cacheReadInputTokens": 0,
    "cacheCreationInputTokens": 0, "webSearchRequests": 0, "costUSD": 0.001,
    "contextWindow": 200000, "maxOutputTokens": 8192}}


def _message(**overrides) -> ResultMessage:
    """A ``ResultMessage`` with sane defaults; overrides for the case."""
    base = dict(
        subtype="success", duration_ms=10, duration_api_ms=8,
        is_error=False, num_turns=2, session_id="sess-f122",
        usage=_USAGE, model_usage=_MODEL_USAGE, total_cost_usd=0.001,
        terminal_reason="completed",
    )
    base.update(overrides)
    return ResultMessage(**base)


def _ok(result: str | None = None, **overrides) -> ResultMessage:
    """A session that completed (optionally saying ``result``)."""
    overrides.setdefault("result", result)
    return _message(**overrides)


def _http(status, subtype="error_during_execution") -> ResultMessage:
    """A session that died on an HTTP status — the brief's shape: an
    error subtype, so ``reason`` names no quota word. Only the status
    says what happened."""
    return _message(subtype=subtype, is_error=True, api_error_status=status)


def _query(*messages, raise_after: Exception | None = None):
    """An injected ``query`` that yields exactly ``messages``, then
    optionally raises (the SDK raising after it delivered a result)."""
    async def query(*, prompt, options, transport=None):
        for message in messages:
            yield message
        if raise_after is not None:
            raise raise_after

    return query


def _record(query_fn, cwd: Path, seat: str = "implementer",
            timeout_min: float = 10.0) -> SessionRecord:
    """The REAL record path: ``run_session`` over a scripted stream."""
    return asyncio.run(run_session(
        seat, "do the task", cwd, max_turns=5, timeout_min=timeout_min,
        query_fn=query_fn, base_url=ZAI_BASE_URL))


def _hang_then(*messages):
    """A stream that goes quiet after ``messages``: the wall clock fires."""
    async def query(*, prompt, options, transport=None):
        for message in messages:
            yield message
        await asyncio.sleep(30)

    return query


# ------------------------------------------------------------ AC-1 helpers --

_BAD_STATUSES = ["402", True, 402.0, [402], {"status": 402}, 1e9]


def _trace_events(tmp_path: Path, record, seat: str) -> dict:
    writer = TraceWriter(tmp_path, "fixture", "20261204T000000Z-f122a1", "T-1")
    events: list[dict] = []
    writer.append = events.append  # type: ignore[method-assign]
    writer.session_end(record, seat)
    assert len(events) == 1
    return events[0]


def test_ac_1(tmp_path: Path):
    """AC-1 — the provider's error status rides the record as data, set
    whatever the subtype is, beside today's ``reason``."""

    # (1) The brief's shape: an error subtype AND a status. Today's
    # reason is kept exactly; the status is added as data.
    record = _record(_query(_http(402)), tmp_path)
    assert record.status == "failed"
    assert record.reason == "error_during_execution", record
    assert record.api_status == 402, record

    # (2) Every SDK result shape that carries the status keeps it:
    # the pinned CLI's (success + is_error), an absent subtype, and an
    # error subtype with is_error false.
    shapes = [
        (_http(402, subtype="success"), "api_error_402", 402),
        (_message(subtype=None, is_error=True, api_error_status=429),
         "api_error_429", 429),
        (_message(subtype="error_during_execution", is_error=False,
                  api_error_status=529), "error_during_execution", 529),
        (_message(subtype="error_max_turns", is_error=True,
                  api_error_status=402), "error_max_turns", 402),
    ]
    for message, reason, status in shapes:
        built = _record(_query(message), tmp_path)
        assert built.status == "failed", (message, built)
        assert built.reason == reason, (message, built.reason)
        assert built.api_status == status, (message, built)

    # (3) No status in the result: None, whatever ended the session.
    for message in (_message(subtype="error_max_turns", is_error=True),
                    _message(subtype="error_during_execution", is_error=True),
                    _message(subtype="success", is_error=True)):
        assert _record(_query(message), tmp_path).api_status is None, message
    # ...the exits that build a record with no result message at all.
    aborted = _record(_hang_then(), tmp_path, timeout_min=0.001)
    assert aborted.status == "aborted" and aborted.api_status is None, aborted
    ended = _record(_query(), tmp_path)
    assert ended.status == "failed" and ended.api_status is None, ended
    crashed = _record(_query(raise_after=ProcessError("exit code 1")), tmp_path)
    assert crashed.status == "failed" and crashed.api_status is None, crashed

    # (4) A non-int status records None — never raw, never a crash.
    for bad in _BAD_STATUSES:
        built = _record(_query(_http(bad)), tmp_path)
        assert built.status == "failed", (bad, built)
        assert built.api_status is None, (bad, built)
    # A completed session keeps the field as data too.
    done = _record(_query(_ok("done", api_error_status=429)), tmp_path)
    assert done.status == "completed" and done.reason is None
    assert done.api_status == 429, done

    # (5) The SDK raises after delivering the result (the real CLI's
    # path: the result frame, then ResultError): the status survives.
    delivered = _record(
        _query(_http(402), raise_after=ResultError(
            "Claude Code returned an error result: API Error: 402",
            data={"subtype": "error_during_execution", "is_error": True,
                  "api_error_status": 402}, exit_code=1)),
        tmp_path)
    assert delivered.status == "failed"
    assert delivered.reason == "error_during_execution (then ResultError)"
    assert delivered.api_status == 402, delivered
    # ...and when it raises with NO result delivered, the exception's
    # own status is the SDK's status all the same.
    bare = _record(_query(raise_after=ResultError(
        "Claude Code returned an error result: API Error: 402",
        data={"subtype": "success", "is_error": True,
              "api_error_status": 402}, exit_code=1)), tmp_path)
    assert bare.status == "failed"
    assert bare.api_status == 402, bare

    # (6) The record file: the field persists, an old file loads with
    # None, and a forged non-int becomes None at the real boundary
    # (the one record validator then has nothing to refuse).
    data = json.loads(json.dumps(record.to_dict()))
    assert data["api_status"] == 402
    assert SessionRecord.from_dict(data).api_status == 402
    old = {key: value for key, value in data.items() if key != "api_status"}
    path = tmp_path / "s-settings-record" / "record.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(old))
    loaded = _read_record_quietly(path)
    assert loaded is not None and loaded.api_status is None, loaded
    for bad in _BAD_STATUSES:
        path.write_text(json.dumps({**old, "api_status": bad}))
        loaded = _read_record_quietly(path)
        assert loaded is not None, bad
        assert loaded.api_status is None, (bad, loaded)
        assert record_field_error(loaded) is None, (bad, loaded)
    path.write_text(json.dumps({**old, "api_status": 402}))
    assert _read_record_quietly(path).api_status == 402

    # (7) The trace's session_end row carries it: the status, None for
    # an unknown or forged shape, None for a record built before F-122.
    assert _trace_events(tmp_path, record, "implementer")["api_status"] == 402
    forged = SessionRecord(seat="reviewer", status="failed",
                           reason="error_during_execution", api_status=True)
    assert _trace_events(tmp_path, forged, "reviewer")["api_status"] is None
    bare_object = SimpleNamespace(status="failed", reason="error_max_turns")
    assert _trace_events(tmp_path, bare_object, "verifier")["api_status"] is None


# ------------------------------------------------------------ AC-2 helpers --

# Today's text match, byte for byte (it stays the fallback, unwidened).
TODAYS_PATTERN = r"(?<!\d)429(?!\d)|rate[ _-]?limit|quota|throttl"


def _failed(reason=None, api_status=None) -> SessionRecord:
    """A failed record with a status set by attribute (so this file's
    red on a tree without the field is the CLASSIFIER's red, not a
    constructor TypeError)."""
    record = SessionRecord(seat="implementer", status="failed", reason=reason)
    record.api_status = api_status
    return record


def test_ac_2(tmp_path: Path):
    """AC-2 — one classifier, data first; the text match only where
    there is no status, exactly as narrow as today."""
    quota = accounting.is_quota

    # (1) The status decides: in the named set, quota whatever the
    # reason says (the brief's case: a 402 with an unrelated reason).
    for status in (402, 429, 529):
        for reason in (None, "error_during_execution", "api_error_402",
                       "ProcessError: exit code 1"):
            assert quota(_failed(reason, status)), (status, reason)

    # (2) Everything else with a status is NOT quota — and a present
    # status decides even when the prose would have matched yesterday.
    for status in (500, 502, 503, 504, 408, 401, 403, 404, 400, 413,
                   422, 424, 200, 301):
        for reason in (None, "api_error_%d" % status):
            assert not quota(_failed(reason, status)), (status, reason)
    assert not quota(_failed("API error: 429 rate limit reached", 500))
    assert not quota(_failed("quota", 400))

    # (3) No status: today's match, no wider and no narrower.
    for reason in ("api_error_429", "ProcessError: API Error: 429 rate "
                   "limit exceeded", "API error: 429 rate limit reached",
                   "ThrottlingException: request throttled",
                   "HTTP 429", "out of quota", "rate-limit", "ratelimit"):
        assert quota(_failed(reason)), reason
    for reason in ("error_max_turns", "error_during_execution",
                   "wall_clock", "no_result_message", "api_error_402",
                   "api_error_500", "CLINotFoundError: not found",
                   "Reached maximum number of turns", "crashed"):
        assert not quota(_failed(reason)), reason
    assert not quota(_failed(None))

    # (4) A completed session never is, whatever it carries.
    for record in (_failed("rate limit", 402), _failed("api_error_429", 429)):
        record.status = "completed"
        assert not quota(record)

    # (5) The set is a named module-level frozenset with exactly the
    # cited members; the fallback is today's regex byte for byte.
    assert isinstance(accounting.QUOTA_API_STATUSES, frozenset)
    assert accounting.QUOTA_API_STATUSES == frozenset({402, 429, 529})
    assert accounting._QUOTA.pattern == TODAYS_PATTERN
    assert accounting._QUOTA.flags & re.IGNORECASE  # case-insensitive, as before

    # (6) The same through the real record path from a scripted
    # ResultMessage: the too-broad probes (each NOT quota), the
    # in-set statuses, and one failure that was quota by the old text
    # and still is (no regression).
    not_quota = [
        _http(500, subtype="success"), _http(401, subtype="success"),
        _http(408, subtype="success"), _http(504, subtype="success"),
        _http(503, subtype="success"),
        _message(subtype="error_max_turns", is_error=True),
        _message(subtype="error_during_execution", is_error=True),
        _message(subtype="error_max_budget_usd", is_error=True),
    ]
    for message in not_quota:
        built = _record(_query(message), tmp_path)
        assert built.status == "failed", message
        assert not quota(built), (message, built.reason, built.api_status)
    for status in (402, 429, 529):
        for subtype in ("success", "error_during_execution", None):
            built = _record(_query(_http(status, subtype=subtype)), tmp_path)
            assert quota(built), (status, subtype, built)
    # a wall-clock abort is not quota
    assert not quota(_record(_hang_then(), tmp_path, timeout_min=0.001))
    # the pre-F-56 shape: the SDK's own text, no result message
    legacy = _record(_query(raise_after=ProcessError(
        "API Error: 429 rate limit exceeded")), tmp_path)
    assert legacy.api_status is None and quota(legacy), legacy

    # (7) No second classifier: across factory/, the quota words appear
    # in exactly one regular expression — the fallback itself.
    words = re.compile(TODAYS_PATTERN, re.IGNORECASE)
    sites: list[str] = []
    # F-55: the fallback moved to factory/pipeline/accounting.py, so the scan
    # reaches into the package — every module under factory/, and the
    # classifier's home names where the one regex is compiled.
    for path in sorted((REPO / "factory").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            named = (isinstance(func, ast.Attribute)
                     and isinstance(func.value, ast.Name)
                     and func.value.id == "re")
            if not named:
                continue
            literals = [arg for arg in node.args
                        if isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)]
            literals += [kw.value for kw in node.keywords
                         if kw.arg == "pattern"
                         and isinstance(kw.value, ast.Constant)
                         and isinstance(kw.value.value, str)]
            for literal in literals:
                if words.search(literal.value):
                    sites.append(f"{path.relative_to(REPO)}:{node.lineno}:"
                                 f" {literal.value}")
    source = (REPO / "factory" / "pipeline" / "accounting.py").read_text().splitlines()
    compiled_on = next(number for number, text in enumerate(source, start=1)
                       if text.startswith("_QUOTA = re.compile("))
    assert sites == [f"factory/pipeline/accounting.py:{compiled_on}: {TODAYS_PATTERN}"], sites

    # (8) Hostile shapes. A status that is not an int, on a duck-typed
    # record, reads as "no status" and never raises; absurd ints are
    # simply not in the set.
    for odd in ([402], {"status": 402}, "402", True, 402.0):
        alien = SimpleNamespace(status="failed", reason="error_during_execution",
                                api_status=odd)
        assert not quota(alien), odd
        alien.reason = "api_error_429"
        assert quota(alien), odd
    # An absurd INT is still an int: it decides, and it is not in the set.
    for status in (-402, -1, 0, 1, 99, 600, 10 ** 400):
        assert not quota(_failed(None, status)), status
        assert not quota(_failed("api_error_429", status)), status
    # A FORGED int is as forgeable as a forged reason — the record file
    # is session-written — so the forgery works, and F-64's free-requeue
    # bound is what caps it (the fourth same-day quota abort counts).
    forged = tmp_path / "f-settings-record" / "record.json"
    forged.parent.mkdir(parents=True, exist_ok=True)
    forged.write_text(json.dumps({
        "seat": "implementer", "status": "failed",
        "reason": "error_during_execution", "api_status": 402}))
    loaded = _read_record_quietly(forged)
    assert loaded is not None and quota(loaded), loaded
    from factory.state import (
        FREE_QUOTA_REQUEUES_PER_DAY,
        attempt_budget_used,
    )

    day = "2026-12-04T10:00:00+00:00"
    aborts = [{"slice_id": "T-1", "started": day, "outcome": "aborted",
               "escalation": "quota_exhausted"}
              for _ in range(FREE_QUOTA_REQUEUES_PER_DAY + 2)]
    assert attempt_budget_used({"attempts": aborts}, "T-1") == 2, aborts


# ------------------------------------------------------------- AC-3 helpers --

_GREEN = {  # the change a passing implementer leaves in the clone
    "impl.py": IMPL_GOOD,
    "tests/test_feature.py": TEST_SOURCE,
}


class _Call:
    """One seat call the orchestrator made."""

    def __init__(self, seat: str, prompt: str, kwargs: dict, index: int):
        self.seat, self.prompt, self.kwargs, self.index = seat, prompt, kwargs, index

    @property
    def resumed(self) -> bool:
        """A repair turn (F-85): the SAME session resumed."""
        return bool(self.kwargs.get("resume"))

    def __repr__(self) -> str:  # pragma: no cover - assertion output
        return f"<{self.seat} #{self.index}{' resume' if self.resumed else ''}>"


class _ThenRaises(NamedTuple):
    """A session that delivers ``message`` and then has the SDK raise
    ``exc`` — the real flow after an API error (the result frame, then
    ResultError)."""

    message: ResultMessage
    exc: Exception


def _default(seat: str) -> ResultMessage:
    if seat == "implementer":
        return _ok("Implemented.", num_turns=3)
    return _ok(_verdict(), num_turns=1)


class MessageSeats:
    """Scripted seats whose EVERY record is built by the real record
    path from a scripted ``ResultMessage``.

    ``**scripts``: one callable per seat, called with the :class:`_Call`
    and returning the ``ResultMessage`` that session "delivers"; a seat
    without a script writes the green change (implementer) and passes.

    The real runner refuses two environment windows in one process, so
    the in-process sessions are serialized here — a fan-out seat still
    returns the record the real path builds, just one at a time.
    """

    def __init__(self, **scripts):
        self.scripts = scripts
        self.calls: list[_Call] = []
        self._log = threading.Lock()
        self._serial = threading.Lock()

    def of(self, seat: str) -> list[_Call]:
        return [call for call in self.calls if call.seat == seat]

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        run_dir = Path(run_dir)
        with self._log:
            call = _Call(seat, prompt, kwargs, len(self.of(seat)) + 1)
            self.calls.append(call)
        if seat == "implementer" and not call.resumed:
            for rel, text in _GREEN.items():
                target = run_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        script = self.scripts.get(seat)
        message = script(call) if script is not None else _default(seat)
        query = (_query(message.message, raise_after=message.exc)
                 if isinstance(message, _ThenRaises) else _query(message))
        with self._serial:
            return _record(query, run_dir, seat)


_REASON_LINE = "quota_exhausted: error_during_execution (HTTP 402)"


def _env(tmp_path: Path, *task_ids: str) -> Env76:
    ids = task_ids or ("T-1",)
    return Env76(tmp_path, tasks=[_task(task_id) for task_id in ids])


def _run(env: Env76, seats, **kwargs):
    kwargs.setdefault("config", FactoryConfig(ci_wait_min=0))
    return env.run(seats, **kwargs)


def _loop(env: Env76, seats):
    """``factory loop`` over the fixture queue (Env76.run_once's seam
    defaults, on the loop entry point)."""
    ledger_approve(env.root, env.queue_path)
    return orch.run_loop(
        env.queue_path, factory_root=env.root, session_runner=seats,
        open_pr=env.open_pr, now=lambda: OFF_PEAK_NOW(),
        protection=lambda r, b: Protection(checked=True, strict=True),
        pr_state=lambda url: "open")


def _trace(env: Env76, run_id: str) -> list[dict]:
    path = env.root / "trace" / "fixture" / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _aborted_as_quota(env: Env76, result, seat: str,
                      reason_line: str = _REASON_LINE) -> dict:
    """The one shape every AC-3 arm ends in: the run stopped as quota,
    the task is back to ready with ONE aborted attempt, nothing was
    published, and the owner-readable reason names the status."""
    assert result.outcome == "quota_exhausted", result
    task = env.task()
    attempts = task["attempts"]
    assert len(attempts) == 1, attempts
    attempt = attempts[0]
    assert attempt["outcome"] == "aborted", attempt
    assert attempt["escalation"] == "quota_exhausted", attempt
    assert task["status"] == "ready", task["status"]
    assert env.prs == []
    assert attempt["reason"] == reason_line, attempt
    # the trace's session_end row for the seat that died carries the status
    assert attempt["note"] == reason_line.removeprefix("quota_exhausted: ")
    rows = [e for e in _trace(env, attempt["run_id"])
            if e["type"] == "session_end" and e["seat"] == seat]
    assert rows and rows[-1]["api_status"] == 402, rows
    return attempt


def test_ac_3(tmp_path: Path):
    """AC-3 — a 402 ends the run as quota, end to end: the implementer,
    a reviewer seat, the verifier fan-out and the reviewer repair."""

    # (1) The implementer answers 402 under `factory loop`: the loop
    # stops, ONE attempt is recorded as aborted, the task is requeued,
    # and no second session starts (T-2 never runs).
    env = _env(tmp_path / "loop", "T-1", "T-2")
    seats = MessageSeats(implementer=lambda call: _http(402))
    loop = _loop(env, seats)
    assert loop.stop_reason == "quota_exhausted", loop
    assert [call.seat for call in seats.calls] == ["implementer"], seats.calls
    attempt = _aborted_as_quota(env, loop.results[0], "implementer")
    t2 = env.task("T-2")
    assert t2["status"] == "ready" and t2["attempts"] == []
    # the stored failure report says which seat died and on what
    stored = json.loads(Path(attempt["validator_report"]).read_text())
    assert stored["stopped"]["seat"] == "implementer"
    assert stored["stopped"]["status"] == "failed"
    assert stored["stopped"]["api_status"] == 402
    assert stored["stopped"]["reason"] == "quota: error_during_execution (HTTP 402)"

    # (2) The same 402 through `factory run`, on one task.
    env2 = _env(tmp_path / "run")
    seats2 = MessageSeats(implementer=lambda call: _http(402))
    _aborted_as_quota(env2, _run(env2, seats2), "implementer")
    assert [call.seat for call in seats2.calls] == ["implementer"]

    # (2b) The pinned CLI's own shape (read off its binary): an API
    # error ends the turn as a success-typed result with is_error, then
    # the SDK raises ResultError. Quota by the status — and the reason
    # already names the number, so the line does not say it twice.
    env2b = _env(tmp_path / "pinned-cli")
    seats2b = MessageSeats(implementer=lambda call: _ThenRaises(
        _http(402, subtype="success"),
        ResultError("Claude Code returned an error result: API Error: 402",
                    data={"subtype": "success", "is_error": True,
                          "api_error_status": 402}, exit_code=1)))
    attempt2b = _aborted_as_quota(
        env2b, _run(env2b, seats2b), "implementer",
        reason_line="quota_exhausted: api_error_402 (then ResultError)")
    stored2b = json.loads(Path(attempt2b["validator_report"]).read_text())
    assert stored2b["stopped"]["api_status"] == 402
    assert stored2b["stopped"]["reason"] == "quota: api_error_402 (then ResultError)"

    # (3) A reviewer seat dies on 402 in the round's fan-out: no verdict
    # is parsed, no re-run, no publish.
    env3 = _env(tmp_path / "reviewer")
    seats3 = MessageSeats(reviewer=lambda call: _http(402))
    _aborted_as_quota(env3, _run(env3, seats3), "reviewer")
    assert [c.seat for c in seats3.calls] == [
        "implementer", "reviewer", "reviewer"], seats3.calls

    # (4) The verifier fan-out: the reviewers raise one minor finding,
    # its verifier dies on 402 — nothing dropped, no second verifier.
    env4 = _env(tmp_path / "verifier")
    seats4 = MessageSeats(
        reviewer=lambda call: _ok(_verdict(_finding(severity="minor"))),
        verifier=lambda call: _http(402))
    _aborted_as_quota(env4, _run(env4, seats4), "verifier")
    assert [c.seat for c in seats4.calls] == [
        "implementer", "reviewer", "reviewer", "verifier"], seats4.calls

    # (5) The reviewer repair (F-85): a seat whose verdict does not
    # parse gets its ONE repair turn, and that turn dies on 402 — the
    # run stops as quota instead of the full re-run.
    env5 = _env(tmp_path / "repair")
    seats5 = MessageSeats(reviewer=lambda call: (
        _http(402) if call.resumed
        else _ok("not a verdict at all", session_id="sess-reviewer")))
    _aborted_as_quota(env5, _run(env5, seats5), "reviewer")
    reviews = seats5.of("reviewer")
    assert len(reviews) == 3, reviews              # two seats, one repair
    assert [c.resumed for c in reviews] == [False, False, True], reviews
    events = _trace(env5, env5.task()["attempts"][0]["run_id"])
    repairs = [e for e in events if e.get("type") == "reviewer_repair"]
    assert len(repairs) == 1 and repairs[0]["outcome"] == "quota", repairs
    assert repairs[0]["api_status"] == 402, repairs

    # (6) The verifier repair (the fan-out's own vote collector): an
    # unparseable vote, a repair turn that dies on 402.
    env6 = _env(tmp_path / "vote-repair")
    seats6 = MessageSeats(
        reviewer=lambda call: _ok(_verdict(_finding(severity="minor"))),
        verifier=lambda call: (
            _http(402) if call.resumed
            else _ok("not a vote", session_id="sess-verifier")))
    _aborted_as_quota(env6, _run(env6, seats6), "verifier")
    votes = seats6.of("verifier")
    assert [c.resumed for c in votes] == [False, True], votes
    assert not any(c.resumed for c in seats6.of("reviewer"))

    # (7) Control: the same seats with no 402 publish — the arms above
    # end as quota because of the status, not because the harness cannot
    # get past a seat.
    env7 = _env(tmp_path / "control")
    assert _run(env7, MessageSeats()).outcome == "pr_opened"


# ------------------------------------------- AC-2: every consumer, one seam --

_PLAIN = "error_during_execution"   # a failure with no quota signal at all
_QUOTA_WORDS = re.compile(TODAYS_PATTERN, re.IGNORECASE)


def _plain(call) -> ResultMessage:
    return _message(subtype=_PLAIN, is_error=True)


def _stopped_as_quota(env: Env76, result) -> dict:
    assert result.outcome == "quota_exhausted", result
    attempts = env.task()["attempts"]
    assert len(attempts) == 1 and attempts[0]["outcome"] == "aborted", attempts
    assert attempts[0]["escalation"] == "quota_exhausted", attempts
    assert env.prs == []
    return attempts[0]


def test_every_consumer_routes_through_is_quota(tmp_path: Path, monkeypatch):
    """AC-2 — every consumer consults the ONE classifier.

    ``is_quota`` is replaced by a predicate that calls quota on a PLAIN
    failure (no status, no quota word) and on nothing else. Each
    consumer path must then stop as quota; a path that classified on
    its own would not react. (test_ac_3 is the other direction: the real
    status reaching each path.)"""

    def plain_failure_is_quota(record) -> bool:
        return getattr(record, "reason", None) == _PLAIN

    monkeypatch.setattr(orch, "is_quota", plain_failure_is_quota)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.is_quota", plain_failure_is_quota)

    # F-55: eval and the importer read the classifier through
    # factory.pipeline.accounting, its home now; the round's own paths still
    # read it in the orchestrator, and the moved review code in
    # factory.pipeline.reviewrun. All see the one predicate.
    import factory.pipeline.accounting as accounting
    import factory.pipeline.reviewrun as reviewrun
    monkeypatch.setattr(accounting, "is_quota", plain_failure_is_quota)
    monkeypatch.setattr(reviewrun, "is_quota", plain_failure_is_quota)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.is_quota", plain_failure_is_quota)

    # the implementer site
    env = _env(tmp_path / "implementer")
    seats = MessageSeats(implementer=_plain)
    _stopped_as_quota(env, _run(env, seats))
    assert [c.seat for c in seats.calls] == ["implementer"]

    # the round's reviewer fan-out
    env = _env(tmp_path / "reviewer")
    seats = MessageSeats(reviewer=_plain)
    _stopped_as_quota(env, _run(env, seats))
    assert len(seats.of("reviewer")) == 2, seats.calls

    # the verifier fan-out
    env = _env(tmp_path / "verifier")
    seats = MessageSeats(
        reviewer=lambda call: _ok(_verdict(_finding(severity="minor"))),
        verifier=_plain)
    _stopped_as_quota(env, _run(env, seats))
    assert len(seats.of("verifier")) == 1, seats.calls

    # the reviewer repair
    env = _env(tmp_path / "repair")
    seats = MessageSeats(reviewer=lambda call: (
        _plain(call) if call.resumed
        else _ok("not a verdict at all", session_id="sess-reviewer")))
    _stopped_as_quota(env, _run(env, seats))
    assert [c.resumed for c in seats.of("reviewer")] == [False, False, True]

    # the F-41 final review (it runs after a fix round passes: round 1's
    # two seats raise a finding, round 2's pass, the final review's two
    # die) — the abort lands on the round's own attempt.
    env = _env(tmp_path / "final-review")
    seats = MessageSeats(reviewer=lambda call: (
        _ok(_verdict(_finding(severity="major"))) if call.index <= 2
        else _plain(call) if call.index >= 5
        else _ok(_verdict())))
    result = _run(env, seats)
    assert result.outcome == "quota_exhausted", result
    attempts = env.task()["attempts"]
    assert [a["outcome"] for a in attempts] == ["fail", "aborted"], attempts
    assert attempts[-1]["escalation"] == "quota_exhausted", attempts
    assert env.prs == []
    assert len(seats.of("reviewer")) == 6, seats.calls

    # the F-86 lint repair (the round's one mechanical-gate repair)
    lint_env = env86(tmp_path / "lint-repair")
    lint_seats = RepairSeats(impl_files=[{"impl.py": IMPL_LINTY}],
                             repair_status="failed", repair_reason=_PLAIN)
    _stopped_as_quota(lint_env, lint_env.run(lint_seats))
    assert lint_seats.repairs == 1

    # eval (F-48 parity): a plain-dead reviewer seat voids the review
    # before any parse or re-run — the same predicate, the same order.
    class PlainReviewer(ScriptedSeats):
        def __call__(self, seat, prompt, run_dir, profile, **kwargs):
            if seat == "reviewer":
                self.calls.append((seat, "plain"))
                return SessionRecord(seat=seat, status="failed",
                                     reason=_PLAIN, num_turns=1)
            return super().__call__(seat, prompt, run_dir, profile, **kwargs)

    repo = build_soloadventurer_fixture(tmp_path / "soloadventurer")
    seats = PlainReviewer(MOCK_SEED_FINDINGS)
    record = run_seed(repo, seed_by_id("mocks-what-it-tests"),
                      session_runner=seats, reviewers=2)
    l2 = record["layers"]["L2"]
    assert l2.get("quota_voided") is True, l2
    assert l2["review_retries"] == 0, l2
    assert [c[0] for c in seats.calls] == ["reviewer", "reviewer"], seats.calls

    # the importer's one repair: the same predicate decides its stop
    repo = _prose_repo(tmp_path / "import")
    root = tmp_path / "import-root"
    plain = SessionRecord(seat="reviewer", status="failed", reason=_PLAIN)
    runner = ScriptedRunner([_completed(_proposal(_broken_wo())), plain])
    monkeypatch.setattr("factory.importer.run_session_sandboxed", runner)
    monkeypatch.setattr(
        "factory.provider._keychain_token",
        lambda service: "tok" if service == "factory-zai" else None)
    importer_fixture_approve(root, repo)
    with pytest.raises(ImportRefused):
        importer.run_import(repo, factory_root=root)
    assert len(runner.calls) == 2, runner.calls  # never a repair of the repair
    traces = sorted((root / "trace" / "prose-demo").glob("*.jsonl"))
    events = [json.loads(line) for line in traces[-1].read_text().splitlines()]
    repairs = [e for e in events if e["type"] == "import_repair"]
    assert repairs[-1]["outcome"] == "quota_stopped", repairs

    # the bench classifies nothing about a session: its one quota notion
    # is the escalation class the orchestrator wrote on the attempt.
    from factory.bench import _INFRA_ESCALATIONS

    assert "quota_exhausted" in _INFRA_ESCALATIONS
    bench = ast.parse((REPO / "factory" / "bench.py").read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(bench)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)}
    quota_words = []
    for node in ast.walk(bench):
        if isinstance(node, ast.Attribute) and node.attr == "api_status":
            pytest.fail("factory/bench.py reads a session record's status")
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings
                and _QUOTA_WORDS.search(node.value)):
            quota_words.append(node.value)
    assert sorted(set(quota_words)) == ["quota_exhausted"], quota_words
